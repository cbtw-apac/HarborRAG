# Test cases: Document reference trên mỗi chunk

Written for: QA và dev làm feature document reference (MCP `vector_search`, `fetch_evidence`, `get_document_context`, chat).

Nguồn yêu cầu: user story "every chunk a tool returns says which document it comes from" (AC1–AC6, kèm yêu cầu về fixed keys, null thay vì omit, one batched Postgres lookup, không thêm LLM call, nằm trong tool size policy HARBORRAG-786, dùng chung model với chat HARBORRAG-1435, tenant isolation HARBORRAG-1464).

Nguồn code đối chiếu (nhánh `dev/v2.0.1`, các file đang thay đổi/thêm mới):
- `packages/harborrag-core/src/harborrag_core/domain/document_ref.py`: `DOCUMENT_REF_KEYS`, `DocumentRef`, `DocumentIdentityLookup`, `complete_ref`, `draft_from_payload`, `draft_from_chunk`
- `packages/harborrag-engine/src/harborrag_engine/retrieval/service/document_refs.py`: `DocumentRefResolver` (một lookup mỗi call)
- `packages/harborrag-engine/src/harborrag_engine/tools/document_ref_schema.py`: `DOCUMENT_REF_SCHEMA` (`additionalProperties: false`, mọi key bắt buộc)
- `packages/harborrag-adapters/.../ingestion_control/document_versions.py` và `document_version_access.py`: triển khai `DocumentIdentityLookup`
- Test có sẵn (untracked): `packages/harborrag-engine/tests/retrieval/service/test_document_refs.py`

---

## 1. Dữ liệu test (fixture)

| Mã | Nội dung | Ghi chú |
|----|----------|---------|
| F-1 | Project `cpm`, tenant A, connection `conn_jira_cpm` | Ingest bằng connector Jira |
| F-2 | Jira issue `CPM-4411` "Senior Go engineer" → `document_id = doc_4411` | `document_kind = jira_issue`, `url` = deep link tới CPM-4411 |
| F-3 | Attachment CV của CPM-4411 → `document_id = doc_4412`, `document_kind = attachment`, `parent_document_id = doc_4411`, `url` = link CPM-4411 | Chunk CV chứa từ khóa dùng để query |
| F-4 | Local file không URL, không pages, `document_kind = file`, `source_type = local` | Dùng cho AC4 |
| F-5 | Tenant B có issue cùng key `CPM-4411` (document_id khác, project/connection khác) | Bắt buộc để test cô lập; key trùng để lộ lỗi lookup không scope tenant |
| F-6 | Bộ chunk "legacy": index trước khi có document keys trong payload (xóa các key `document_*`, `connection_id`, `source_scope_id`, `web_url`, `citation_locator` khỏi payload, giữ bảng `document` trong Postgres) | Dùng cho AC3 |
| F-7 | Worst-case fixture của HARBORRAG-786 | Dùng cho AC6 |

Chuẩn bị: ghi lại `chunk_id` của chunk CV (F-3) từ AC1 để dùng ở AC2.

---

## 2. Test cases

Cột "Evidence" là thứ phải lưu lại làm bằng chứng (file JSON response, log trace, diff). Cột "Loại" là `Auto` (pytest/integration), `Manual` (chạy tay qua MCP client), hoặc `Auto+Manual`.

### AC1 — Chunk carries its document

| ID | Loại | Mục tiêu | Bước | Kết quả mong đợi | Evidence |
|----|------|----------|------|------------------|----------|
| TC-01 | Auto | Mọi result có đủ 13 key | 1. Ingest F-1..F-3. 2. Gọi `vector_search` với query khớp CV, `limit` mặc định. 3. Với mỗi result, lấy `document`. | Mỗi `document` có đủ đúng 13 key theo `DOCUMENT_REF_KEYS`: `document_id, document_version_id, document_kind, title, source_key, source_type, connection_id, project_id, url, parent_document_id, page, section_path, updated_at`. Không key nào thiếu. | JSON response đầy đủ; assert `set(document.keys()) == set(DOCUMENT_REF_KEYS)` |
| TC-02 | Auto+Manual | Chunk CV đúng giá trị attachment | 1. Gọi `vector_search` như TC-01. 2. Lấy result có `document.document_kind == "attachment"`. | `document_kind = "attachment"`; `parent_document_id = "doc_4411"` (id của CPM-4411); `source_key` = tên file CV hoặc key nội bộ của attachment (không phải `CPM-4411`); `url` mở ra đúng CPM-4411 (không phải trang attachment). | JSON result; ảnh/URL mở thử trên trình duyệt |
| TC-03 | Auto | Chunk Jira issue đúng giá trị gốc | 1. Query khớp mô tả CPM-4411 (không khớp CV). 2. Lấy result của issue. | `document_kind = "jira_issue"`; `source_key = "CPM-4411"`; `source_type = "jira"`; `parent_document_id = null`; `project_id = "cpm"` (hoặc source scope tương ứng); `url` là deep link CPM-4411. | JSON result |
| TC-04 | Auto | Phân biệt attachment và parent trong `url` | So sánh `url` của TC-02 và TC-03. | Hai `url` giống nhau (cùng trỏ CPM-4411). `url` của attachment không trỏ tới attachment trực tiếp trừ khi connector cung cấp đúng deep link đó. | Diff hai URL |
| TC-05 | Auto | `document_version_id` là version đã index | 1. Ingest CPM-4411 phiên bản 1 → chunk v1. 2. Cập nhật issue, ingest lại → v2. 3. Query. | Chunk mới có `document_version_id` của v2; `document_id` không đổi giữa v1 và v2 ("stable across versions"). | Hai response trước/sau; so sánh `document_id` và `document_version_id` |

### AC2 — All chunk-returning tools agree

| ID | Loại | Mục tiêu | Bước | Kết quả mong đợi | Evidence |
|----|------|----------|------|------------------|----------|
| TC-06 | Auto | `document` giống nhau giữa 3 tool | 1. Lấy `chunk_id` của chunk CV từ TC-02. 2. Gọi `fetch_evidence(chunk_id)`, `get_document_context(chunk_id)`. 3. Lấy `document` từ cả ba response. | Ba object `document` **bằng nhau tuyệt đối** sau khi serialize canonical JSON (sort key). Không tool nào thêm/bớt key, không khác kiểu dữ liệu (`null` vs `""`, `[]` vs `null`). | 3 file JSON; script so sánh `json.dumps(..., sort_keys=True)` |
| TC-07 | Auto | Không tool nào trả `document = null` cho chunk có thật | Lặp TC-06 cho 5 chunk khác nhau (CV, issue, local file F-4, legacy F-6). | Không có `document: null` ở các tool chunk-returning. | Log các response |

### AC3 — Legacy data is back-filled in one query

| ID | Loại | Mục tiêu | Bước | Kết quả mong đợi | Evidence |
|----|------|----------|------|------------------|----------|
| TC-08 | Auto | Payload legacy được điền đủ | 1. Bật fixture F-6 (payload thiếu document keys). 2. Gọi `vector_search` với `limit = 20`. 3. Kiểm tra từng `document`. | Mỗi result có object `document` **đủ mọi key**, và mọi key có giá trị thật khi dữ liệu có trong bảng `document`: `document_kind, title, source_key, source_type, connection_id, project_id, url, updated_at` không được `null` nếu bảng `document` có giá trị; `parent_document_id` được điền cho attachment. | JSON response; bảng so sánh key-by-key cho 20 result |
| TC-09 | Auto | Đúng một lookup Postgres cho cả call | 1. Như TC-08. 2. Bật trace (span/log) của `DocumentRefResolver` và câu SQL/Repo gọi `document_identities`. 3. Đếm. | Đúng **1** lần gọi `document_identities` cho call, và 1 câu SQL (không phải 20). Document id được dedupe (20 chunk / 5 document → vẫn 1 lookup). | Trace có đếm số span DB; screenshot hoặc log dòng trace |
| TC-10 | Auto | Không lookup khi payload đã đủ | Query với payload đầy đủ (ingest sau khi có change). | Không có lookup nào trong trace (`needs_lookup == False` cho mọi draft). | Trace: 0 lookup |
| TC-11 | Auto | Lookup lỗi thì degrade, không fail tool | Mock `document_identities` raise exception. | Tool vẫn trả chunk (đã được authorize); các key bị thiếu là `null`, key vẫn có mặt; có một log warning. Không có HTTP 500. | Response + log warning |
| TC-12 | Auto | Lookup không trả identity cho document | Mock lookup trả map rỗng. | Giữ giá trị từ payload; key thiếu là `null`. | Response |

> **Lưu ý cần kiểm tra (xem mục 4):** `DocumentIdentity` hiện chỉ có `connector_type, connection_id, source_scope_id, source_item_id, source_item_to_document`. Nếu đúng vậy, `complete_ref` **không điền** được `document_kind`, `title`, `url`, `updated_at`. TC-08 sẽ fail ở các key này cho đến khi lookup được mở rộng. Đây là kiểm tra quan trọng nhất của AC3.

### AC4 — Unknown values are null

| ID | Loại | Mục tiêu | Bước | Kết quả mong đợi | Evidence |
|----|------|----------|------|------------------|----------|
| TC-13 | Auto+Manual | Local file không URL, không pages | 1. Ingest F-4 (không `web_url`, không `citation_locator.page_start`). 2. Query chunk đó. | `url = null` và `page = null`; **cả hai key vẫn có mặt** trong JSON (không bị bỏ). `parent_document_id = null`. | JSON response; assert `"url" in document and document["url"] is None` |
| TC-14 | Auto | Không key nào bị omit trong mọi trường hợp unknown | Chạy schema validation với `DOCUMENT_REF_SCHEMA` trên mọi result của TC-13 và F-6. | Không lỗi `required`; không lỗi `additionalProperties`. | Output của validator |
| TC-15 | Auto | `section_path` khi không biết | Chunk không có heading. | Theo spec, unknown là `null`; code hiện trả `[]`. **Cần chốt** (xem mục 4). TC này ghi lại hành vi thực tế và đánh dấu pass theo quyết định đã chốt. | JSON response |

### AC5 — Isolation is preserved

| ID | Loại | Mục tiêu | Bước | Kết quả mong đợi | Evidence |
|----|------|----------|------|------------------|----------|
| TC-16 | Auto | Không lộ document tenant B | 1. Có F-5 (tenant B cũng có `CPM-4411`). 2. Gọi `vector_search`, `fetch_evidence`, `get_document_context` bằng key tenant A, query khớp cả hai tenant. | Không `document` nào có `document_id` của tenant B, không `project_id`/`connection_id` của tenant B. `source_key = CPM-4411` ở đây phải là của tenant A (kiểm `document_id` = `doc_4411`). | Toàn bộ response; danh sách id tenant B và kết quả grep (phải rỗng) |
| TC-17 | Auto | Lookup scope theo tenant | Gọi `DocumentRefResolver.resolve(tenant_A, drafts)` với draft có `document_id` thuộc tenant B. | Lookup trả về không có `document_id` tenant B; ref giữ giá trị payload, không nhận identity của tenant B. | Test unit + assert trên adapter SQL có `WHERE tenant_id = ...` |
| TC-18 | Auto | Parent của attachment không nhảy sang tenant khác | Attachment của tenant A có `parent_source_key = CPM-4411`; tenant B có `CPM-4411` khác. | `parent_document_id` là `doc_4411` (tenant A), không phải id tenant B. | JSON response |

### AC6 — Size and determinism

| ID | Loại | Mục tiêu | Bước | Kết quả mong đợi | Evidence |
|----|------|----------|------|------------------|----------|
| TC-19 | Auto | Worst-case trong policy | Chạy `vector_search` với F-7 (worst case HARBORRAG-786). Đo kích thước response (byte) gồm cả object `document`. | Kích thước ≤ giới hạn của tool size policy (HARBORRAG-786). `document` được tính trong budget. | Số byte; so với ngưỡng policy |
| TC-20 | Auto | Deterministic | Gọi `vector_search` hai lần cùng input. | Hai response **byte-identical** sau khi bỏ các trường timing (ví dụ `duration_ms`, `timings`). | `diff response1.json response2.json` (sau khi strip timing) → rỗng |
| TC-21 | Auto | Không có LLM call | Đọc trace của TC-20. | Không có span/call tới LLM provider trong trace. | Trace; grep tên span LLM → 0 |
| TC-22 | Auto | Ổn định khi thứ tự lookup thay đổi | Chạy lại TC-20 với thứ tự kết quả khác (shuffle index đầu vào). | Output `document` vẫn như cũ; `parent_document_id` không đổi. | Diff |

### Cross-cutting

| ID | Loại | Mục tiêu | Bước | Kết quả mong đợi | Evidence |
|----|------|----------|------|------------------|----------|
| TC-23 | Auto | Một model dùng chung cho MCP và chat (HARBORRAG-1435) | Serialize cùng một `DocumentRef` qua đường MCP và qua contract `reader.py` (`ReaderResult.document`). | Hai output có cùng key và giá trị. | Test contract so sánh hai dict |
| TC-24 | Auto | Tool không trả chunk không đổi | Gọi tool không có chunk (ví dụ tool liệt kê, health). | Output giống hệt baseline trước thay đổi; không có key `document` mới. | Diff với snapshot baseline |
| TC-25 | Manual | Dữ liệu legacy trên môi trường thật | Trên staging có dữ liệu cũ, gọi `vector_search` `limit=20`. | Giống TC-08, TC-09 trên dữ liệu thật. | Response + trace |
| TC-26 | Auto | Graph/entity tool trả supporting chunk có `document` | 1. Gọi `search_graph_triplets` (`graph_service.py`) và `expand_subgraph` (`retrieval/service/contracts.py`) có trả chunk hỗ trợ. 2. Lấy chunk CV (F-3) qua đường graph và qua `vector_search`. | Mỗi chunk từ graph/entity tool có đủ 13 key; object `document` của cùng chunk giống hệt với `vector_search`. Tool không trả chunk thì không đổi (xem TC-24). | JSON response của hai đường; diff canonical |
| TC-27 | Auto | `page` và `section_path` có giá trị thật | 1. Ingest một CV PDF, chunk nằm ở trang 3 dưới heading "Experience". 2. Query chunk đó. | `page = 3`; `section_path = ["Experience"]` (đúng kiểu `int` và `list[str]`). | JSON response |
| TC-28 | Auto+Manual | Chat dùng cùng object `document` (HARBORRAG-1435) | 1. Hỏi chat một câu mà câu trả lời trích CV (F-3). 2. Lấy citation/evidence chat dùng để trích. 3. So với `document` của `vector_search` cho cùng `chunk_id`. | Object `document` trong citation chat giống hệt MCP, cùng 13 key và giá trị. Chat không tự tạo model riêng. | Response chat (JSON hoặc log); diff với TC-06 |
| TC-29 | Auto | Nhóm kết quả theo document không cần gọi thêm | 1. Query trả nhiều chunk của cùng `CPM-4411` (issue + nhiều chunk CV). 2. Nhóm kết quả theo `document.document_id`. | Các chunk cùng document có `document_id` và `document_version_id` giống nhau; số nhóm đúng bằng số document khác nhau trong kết quả. Không chunk nào thiếu `document_id`. | JSON response; script nhóm và đếm |

---

## 3. Tiêu chí pass

- AC1–AC6 đều có ít nhất một TC pass có evidence đã lưu.
- TC-08 và TC-09 là điều kiện bắt buộc để đóng AC3.
- TC-16 (cô lập tenant) là chặn release: không được có một kết quả nào lộ tenant B.
- TC-20 (byte-identical) là chặn release cho AC6.

---

## 4. Điểm chưa rõ / lệch giữa spec và code

1. **Lookup Postgres chưa đủ để điền đủ AC3 (quan trọng).** `DocumentIdentity` chỉ có `connector_type, connection_id, source_scope_id, source_item_id, source_item_to_document`. Không có `document_kind`, `title`, `url`, `updated_at`, và `complete_ref` không điền các key này. Cần kiểm tra bảng `document` có các cột đó không, rồi mở rộng `DocumentIdentity` và adapter. Nếu không, TC-08 fail.
2. **`document_kind` enum.** Spec ghi ví dụ `jira_issue / attachment / page / file`. Code docstring ghi `confluence_page`, `local_file`. Cần chốt một bộ giá trị, dùng cho cả spec và code.
3. **`section_path` khi unknown.** Spec: unknown là `null`. Code: `()` → `[]`. Cần chốt `[]` hay `null`. TC-15 đánh dấu theo quyết định này.
4. **`document` có thể là `null`.** `reader.py` khai báo `document: DocumentRef | None`, và `document_ref_schema.py` có `NULLABLE_DOCUMENT_REF_SCHEMA` cho "in-process fake". Spec yêu cầu mọi chunk có object `document`. Cần xác nhận `null` chỉ dành cho kết quả không phải chunk thật (fake/test), không xuất hiện ở tool thật.
5. **`page` chỉ lấy `page_start`.** Spec mô tả "location of the chunk". Nếu chunk trải nhiều trang, cần quyết định có giữ `page_start` hay không. Hiện code giữ `page_start`.
6. **Lỗi lookup bị nuốt (TC-11).** Code log warning và trả `null` thay vì fail. Đây là lựa chọn của implementation, không có trong spec. Cần PO/tech lead xác nhận có chấp nhận không.
7. **`updated_at` của legacy.** Payload cũ không có `last_modified`; nếu bảng `document` không lưu thời điểm source-update của version, key này sẽ luôn `null` cho legacy.

---

## 5. Thứ tự chạy gợi ý

1. Unit: `test_document_refs.py` (đã có) + TC-14, TC-17, TC-11, TC-12.
2. Integration với Postgres và vector store thật: TC-01..TC-10, TC-13, TC-16, TC-18, TC-20..TC-22.
3. Contract: TC-23, TC-24.
4. Manual trên staging: TC-02 (mở URL), TC-25, TC-28.
5. Bổ sung: TC-26 (graph/entity), TC-27 (page/section), TC-29 (nhóm theo document).
