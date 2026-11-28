# Shared interface contract (all streams code against this)

## spec2driver.ledger (Wave 1 owns)
class BudgetExceededError(RuntimeError)
def compute_cost_usd(input_tokens:int, cached_tokens:int, output_tokens:int) -> float   # exact spec formula
def pricing_tier(input_tokens:int) -> Literal["standard_le_200k","long_gt_200k"]
class BudgetLedger:
    def __init__(self, db_path: Path, trace_path: Path, hard_cap_usd: float = 8.50)
    def reserve_budget(self, *, chip_id, stage, estimated_cost_usd: float) -> str        # reservation_id; raises BudgetExceededError
    def commit_call(self, reservation_id: str, *, chip_id, stage, model, reasoning_effort, ingest_mode, pages,
                    preflight_input_tokens, input_tokens, cached_tokens, output_tokens, reasoning_tokens,
                    latency_ms, status, prompt_preview, response_preview) -> TraceRecord   # appends trace.jsonl
    def release_reservation(self, reservation_id: str) -> None
    def total_spent_usd(self) -> float
    def spent_by_stage(self) -> dict[str, float]
    def summary(self) -> dict  (calls, tokens, cached, cache_hit_pct, calls_over_200k, ...)

## spec2driver.ember_client (Wave 1 owns)
class ContextBudgetError(RuntimeError): .input_tokens: int
class EmberAPIError(RuntimeError)
@dataclass class EmberUsage: input_tokens, cached_tokens, output_tokens, reasoning_tokens
@dataclass class EmberResponse: call_id: str, text: str, parsed: dict | None, usage: EmberUsage,
                                cost_usd: float, latency_ms: int, preflight_input_tokens: int
class EmberClient:
    def __init__(self, settings: Settings, ledger: BudgetLedger, *, openai_client=None, http_client=None)
    async def count_input_tokens(self, *, input: list[dict], text: dict | None = None) -> int
    async def create_response(self, *, chip_id: str, stage: Stage, effort: Effort, input: list[dict],
                              schema_name: str | None = None, json_schema: dict | None = None,
                              max_output_tokens: int | None = None, pages: list[int] = (),
                              ingest_mode: str = "png") -> EmberResponse
    async def aclose(self)
Input message shape (Responses API):
  [{"role":"developer","content":[{"type":"input_text","text": STATIC_PREFIX}]},
   {"role":"user","content":[{"type":"input_text","text": chip metadata}, {"type":"input_image","image_url":"data:image/png;base64,..."} | {"type":"input_file","filename":"slice.pdf","file_data":"data:application/pdf;base64,..."} ...]}]

## spec2driver.codegen / verifier / invariants (Wave 2 owns)
invariants.check_ir(ir: RegisterMapIR) -> list[VerificationFailure]
codegen.generate_crate(ir: RegisterMapIR, crate_dir: Path) -> None
codegen.write_workspace(workspace_dir: Path, members: list[str]) -> None
codegen.sanitize_register_name(str) / sanitize_field_name(str) / rust_ident(str)
verifier.verify_chip(chip_id: str, ir: RegisterMapIR, crate_dir: Path, *, cargo_target_dir: Path | None = None) -> VerifyReport
verifier.averify_chip(...) async wrapper (subprocess via asyncio)

## models (already exists, Wave 0): src/spec2driver/models.py — RegisterMapIR, Register, BitField, Bus, ChipIdCheck,
InitStep, TriagePage, TriageWindowResult, TriageResult, RepairPatch, TraceRecord, BenchmarkReport,
VerificationFailure, VerifyReport, load_schema(title), load_schema_text(title)
config: src/spec2driver/config.py — load_settings(), Settings, MAX_OUTPUT_TOKENS, PREFLIGHT_MAX_INPUT_TOKENS, ALLOWED_EFFORTS

## Wave 3 (pdf_tools / prompts / triage / extract / checkpoint)
pdf_tools.get_pdf_info(pdf_path) -> PdfInfo(page_count, file_size_bytes, sha256, has_extractable_text)
pdf_tools.render_page_png_bytes(pdf_path, page_1idx, dpi=150, grayscale=True) -> bytes
pdf_tools.build_page_media_blocks(pdf_path, pages_1idx, mode, dpi) -> list[dict]
prompts.build_triage_prefix() / build_extraction_prefix() / build_repair_prefix()   # static developer message
prompts.build_repair_user_message(failures, ir_slice_json, pages, media_blocks)
triage.triage_chip(client, *, chip_id, part_number, vendor, pdf_path, work_dir, mode, force=False, window_size=12, semaphore=None) -> TriageResult
extract.extract_chip(client, *, chip_id, part_number, vendor, expected_protocol, pdf_path, triage, work_dir, mode, force=False, chunk_size=8, semaphore=None) -> RegisterMapIR
checkpoint.atomic_write_json(path, data) / checkpoint.load_model(path, ModelCls) -> Model | None

## Wave 4 (healer / pipeline)
healer_patch.localize_pages(ir, failures, page_count) / ir_slice(ir, failures) / apply_patch(ir, patch)   # exists
healer.heal_chip(client, *, ir, report, pdf_path, crate_dir, page_count, verify, ledger, max_retries=2) -> tuple[RegisterMapIR, VerifyReport]
   verify: async callable (chip_id, ir, crate_dir) -> VerifyReport  (injected; production = verifier.averify_chip)
pipeline.run_pipeline(chips: list[ChipJob], *, deps: PipelineDeps, concurrency=6, cargo_concurrency=2, force=False, on_event=None) -> list[ChipOutcome]
   PipelineDeps bundles injected async callables (triage, extract, verify, heal) so the orchestrator is unit-testable with fakes.
