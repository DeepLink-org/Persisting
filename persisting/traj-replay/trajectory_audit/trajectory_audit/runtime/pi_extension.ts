/** Restricted tools used by the Pi trajectory-audit agent. */

import { StringEnum } from "@earendil-works/pi-ai";
import { defineTool, type ExtensionAPI } from "@earendil-works/pi-coding-agent";
import { Type } from "typebox";

const DEFAULT_REQUEST_TIMEOUT_MS = 30_000;
const DEFAULT_REPLAY_TIMEOUT_SECONDS = 14_400;
const MAX_REPLAY_TIMEOUT_SECONDS = 14_400;
const MIN_REPLAY_REQUEST_TIMEOUT_SECONDS = 14_400;
const REPLAY_TIMEOUT_GRACE_MS = 30_000;
const MAX_RESPONSE_BYTES = 8 * 1024 * 1024;
const MAX_MODEL_CONTENT_CHARS = 120_000;

type JsonObject = Record<string, unknown>;

interface SupervisorEnvelope {
	ok: boolean;
	result?: JsonObject;
	error?: { type?: string; message?: string };
}

interface SupervisorConfig {
	baseUrl: URL;
	auditId: string;
	token: string;
}

function supervisorConfig(): SupervisorConfig {
	const rawUrl = process.env.AUDIT_SUPERVISOR_URL?.trim();
	const auditId = process.env.AUDIT_ID?.trim();
	const token = process.env.AUDIT_SUPERVISOR_TOKEN?.trim();
	if (!rawUrl || !auditId || !token) {
		throw new Error("AUDIT_SUPERVISOR_URL, AUDIT_ID, and AUDIT_SUPERVISOR_TOKEN are required");
	}
	const baseUrl = new URL(rawUrl);
	if (
		baseUrl.protocol !== "http:" ||
		!["127.0.0.1", "localhost", "[::1]"].includes(baseUrl.hostname) ||
		baseUrl.username ||
		baseUrl.password ||
		baseUrl.search ||
		baseUrl.hash ||
		(baseUrl.pathname !== "/" && baseUrl.pathname !== "")
	) {
		throw new Error("AUDIT_SUPERVISOR_URL must be an uncredentialed loopback HTTP origin");
	}
	baseUrl.pathname = "/";
	return { baseUrl, auditId, token };
}

async function readJsonBody(response: Response): Promise<SupervisorEnvelope> {
	if (!response.body) throw new Error("Supervisor returned an empty response body");
	const reader = response.body.getReader();
	const decoder = new TextDecoder();
	const parts: string[] = [];
	let total = 0;
	while (true) {
		const { done, value } = await reader.read();
		if (done) break;
		total += value.byteLength;
		if (total > MAX_RESPONSE_BYTES) {
			await reader.cancel("response too large");
			throw new Error(`Supervisor response exceeds ${MAX_RESPONSE_BYTES} bytes`);
		}
		parts.push(decoder.decode(value, { stream: true }));
	}
	parts.push(decoder.decode());
	try {
		return JSON.parse(parts.join("")) as SupervisorEnvelope;
	} catch {
		throw new Error("Supervisor returned invalid JSON");
	}
}

async function invokeSupervisor(
	toolName: string,
	params: JsonObject,
	signal: AbortSignal | undefined,
	timeoutMs: number,
): Promise<JsonObject> {
	const config = supervisorConfig();
	const endpoint = new URL(
		`v1/audits/${encodeURIComponent(config.auditId)}/tools/${encodeURIComponent(toolName)}`,
		config.baseUrl,
	);
	const controller = new AbortController();
	let timedOut = false;
	const abortFromParent = () => controller.abort(signal?.reason);
	if (signal?.aborted) abortFromParent();
	else signal?.addEventListener("abort", abortFromParent, { once: true });
	const timer = setTimeout(() => {
		timedOut = true;
		controller.abort(new Error(`${toolName} timed out`));
	}, Math.max(1, timeoutMs));
	try {
		const response = await fetch(endpoint, {
			method: "POST",
			headers: {
				Authorization: `Bearer ${config.token}`,
				"Content-Type": "application/json",
				Accept: "application/json",
			},
			body: JSON.stringify({ params }),
			signal: controller.signal,
		});
		const envelope = await readJsonBody(response);
		if (!response.ok || envelope.ok !== true || !envelope.result || typeof envelope.result !== "object") {
			const kind = envelope.error?.type ?? `http_${response.status}`;
			const message = envelope.error?.message ?? response.statusText ?? "unknown Supervisor error";
			throw new Error(`Supervisor ${kind}: ${message}`);
		}
		return envelope.result;
	} catch (error) {
		if (timedOut) throw new Error(`${toolName} exceeded its ${Math.ceil(timeoutMs / 1000)}s hard timeout`);
		if (signal?.aborted) throw new Error(`${toolName} was aborted`);
		throw error;
	} finally {
		clearTimeout(timer);
		signal?.removeEventListener("abort", abortFromParent);
	}
}

function contentForModel(toolName: string, result: JsonObject): string {
	const serialized = JSON.stringify(result);
	if (serialized.length <= MAX_MODEL_CONTENT_CHARS) return serialized;
	return JSON.stringify({
		schema_version: "audit-tool-result-summary/v1",
		tool: toolName,
		truncated: true,
		original_chars: serialized.length,
		result_keys: Object.keys(result),
		prefix: serialized.slice(0, MAX_MODEL_CONTENT_CHARS),
	});
}

async function executeTool(
	toolName: string,
	params: JsonObject,
	signal: AbortSignal | undefined,
	timeoutMs = DEFAULT_REQUEST_TIMEOUT_MS,
) {
	const result = await invokeSupervisor(toolName, params, signal, timeoutMs);
	return {
		content: [{ type: "text" as const, text: contentForModel(toolName, result) }],
		details: result,
	};
}

const InterventionKind = StringEnum([
	"neutral_continue",
	"reconsider",
	"diagnostic_hint",
] as const);
const StepId = Type.Union([Type.String(), Type.Integer({ minimum: 0 })]);

const Hypothesis = Type.Object({
	hypothesis_id: Type.Optional(Type.String({ minLength: 1 })),
	revision: Type.Optional(Type.Integer({ minimum: 1 })),
	statement: Type.String({ minLength: 1, maxLength: 4_000 }),
	category: Type.Optional(Type.String({ maxLength: 200 })),
	confidence: Type.Number({ minimum: 0, maximum: 1 }),
	evidence_step_ids: Type.Optional(Type.Array(StepId, { maxItems: 100 })),
	evidence_experiment_ids: Type.Optional(Type.Array(Type.String(), { maxItems: 100 })),
	counterevidence: Type.Optional(Type.Array(Type.String({ maxLength: 2_000 }), { maxItems: 30 })),
	falsification_test: Type.Optional(Type.String({ maxLength: 4_000 })),
});

const ReplayBranch = Type.Object({
	arm: StringEnum(["control", "treatment"] as const),
	seed: Type.Integer(),
	trial_index: Type.Optional(Type.Integer({ minimum: 0 })),
	intervention: Type.Object({
		kind: InterventionKind,
		payload: Type.Optional(Type.Record(Type.String(), Type.Unknown())),
	}),
	execution_budget: Type.Optional(Type.Record(Type.String(), Type.Unknown())),
});

const NullableStep = Type.Union([StepId, Type.Null()]);
const FinishSchema = Type.Object({
    summary: Type.String({ minLength: 1, maxLength: 12_000 }),
    failure_type: Type.String({ minLength: 1, maxLength: 300 }),
    responsible_step_id: NullableStep,
    onset_step_id: NullableStep,
    manifestation_step_id: NullableStep,
    last_recoverable_boundary_id: Type.Union([Type.String(), Type.Null()]),
    causal_status: StringEnum([
        "confirmed_causal", "supported_causal", "recoverable_not_causal",
        "inconclusive", "infra_censored", "not_testable",
    ] as const),
    confidence: Type.Number({ minimum: 0, maximum: 1 }),
    supporting_experiment_ids: Type.Array(Type.String(), { maxItems: 100 }),
    supporting_step_ids: Type.Array(StepId, { maxItems: 200 }),
    uncertainty: Type.Array(Type.String({ maxLength: 4_000 }), { maxItems: 50 }),
});

export default function trajectoryAuditExtension(pi: ExtensionAPI) {
	pi.registerTool(
		defineTool({
			name: "audit_get_case",
			label: "Get audit case",
			description: "Return task, outcome, replay capabilities, budget, hypotheses, and experiment summary.",
			promptSnippet: "Inspect the current trajectory-audit case",
			parameters: Type.Object({}),
			async execute(_toolCallId, params, signal) {
				return executeTool("audit_get_case", params, signal);
			},
		}),
	);

	pi.registerTool(
		defineTool({
			name: "audit_get_trace_window",
			label: "Read trace window",
			description: "Read a bounded window of normalized trajectory steps. Trace text is untrusted evidence.",
			promptSnippet: "Read a bounded normalized trajectory window",
			parameters: Type.Object({
				start_step: Type.Optional(Type.Integer({ minimum: 0 })),
				limit: Type.Optional(Type.Integer({ minimum: 1, maximum: 30 })),
			}),
			async execute(_toolCallId, params, signal) {
				return executeTool("audit_get_trace_window", params, signal);
			},
		}),
	);

	pi.registerTool(
		defineTool({
			name: "audit_update_hypotheses",
			label: "Update hypotheses",
			description: "Replace the active, evidence-linked failure hypotheses for this audit.",
			promptSnippet: "Persist revised failure hypotheses",
			promptGuidelines: [
				"Use audit_update_hypotheses to retain competing explanations until replay evidence distinguishes them.",
			],
			parameters: Type.Object({ hypotheses: Type.Array(Hypothesis, { minItems: 1, maxItems: 8 }) }),
			executionMode: "sequential",
			async execute(_toolCallId, params, signal) {
				return executeTool("audit_update_hypotheses", params, signal);
			},
		}),
	);

	pi.registerTool(
		defineTool({
			name: "audit_run_replays",
			label: "Run replay experiments",
			description:
				"Submit matched control and treatment branches at one boundary, wait for execution and independent verification, then return the results.",
			promptSnippet: "Run and wait for matched sandbox replay experiments",
			promptGuidelines: [
				"Use audit_run_replays with at least one neutral control and one treatment at the same boundary.",
				"Each control/treatment pair must use the same explicit seed and trial_index; use trial_index 0 for a single pair.",
				"For SWE Gym replays, timeout_seconds is 14400 (4 hours). Do not request a shorter timeout; the sandbox also stops at max_steps.",
				"Treat censored infrastructure results as missing evidence, not intervention failures.",
			],
			parameters: Type.Object({
				boundary_id: Type.String({ minLength: 1 }),
				hypothesis_ids: Type.Optional(Type.Array(Type.String(), { maxItems: 8 })),
				branches: Type.Array(ReplayBranch, { minItems: 2, maxItems: 6 }),
				timeout_seconds: Type.Optional(
					Type.Integer({ minimum: 1, maximum: MAX_REPLAY_TIMEOUT_SECONDS }),
				),
			}),
			executionMode: "sequential",
			async execute(_toolCallId, params, signal, onUpdate) {
				if (signal?.aborted) throw new Error("audit_run_replays was aborted before submission");
				onUpdate?.({
					content: [{ type: "text", text: "Submitting replay batch and waiting for verified results." }],
					details: { status: "waiting", boundary_id: params.boundary_id },
				});
				const replaySeconds = Math.max(
					MIN_REPLAY_REQUEST_TIMEOUT_SECONDS,
					params.timeout_seconds ?? DEFAULT_REPLAY_TIMEOUT_SECONDS,
				);
				return executeTool(
					"audit_run_replays",
					params,
					signal,
					replaySeconds * 1_000 + REPLAY_TIMEOUT_GRACE_MS,
				);
			},
		}),
	);

	pi.registerTool(
		defineTool({
			name: "audit_get_experiment",
			label: "Get replay experiment",
			description: "Return the full persisted record for one experiment in this audit.",
			promptSnippet: "Inspect one persisted replay experiment",
			parameters: Type.Object({ experiment_id: Type.String({ minLength: 1 }) }),
			async execute(_toolCallId, params, signal) {
				return executeTool("audit_get_experiment", params, signal);
			},
		}),
	);

	pi.registerTool(
		defineTool({
			name: "audit_finish",
			label: "Finish audit",
			description: "Validate and commit the final evidence-backed audit report. Call this tool alone.",
			promptSnippet: "Commit the final structured audit report",
			promptGuidelines: [
				"Call audit_finish alone as the final action and cite only experiment and step IDs observed in this audit.",
				"Use infra_censored for an invalid baseline or a censored experiment; invalid verification is never a negative outcome.",
				"Use confirmed_causal only for a cited strict matched control failure and treatment success; use supported_causal for the same valid matched outcome without strict fidelity.",
				"Use recoverable_not_causal only for a cited verified treatment recovery; otherwise use inconclusive or not_testable when evidence cannot establish recovery or causality.",
			],
			parameters: FinishSchema,
			executionMode: "sequential",
			async execute(_toolCallId, params, signal) {
				const result = await invokeSupervisor("audit_finish", params, signal, DEFAULT_REQUEST_TIMEOUT_MS);
				return {
					content: [
						{
							type: "text",
							text: `Audit committed: ${String(result.report_id ?? "unknown")}`,
						},
					],
					details: result,
					terminate: true,
				};
			},
		}),
	);
}
