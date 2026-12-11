# Báo cáo Day 25: SRE cho dịch vụ LLM

Họ tên: Đỗ Quốc Khánh · MSSV: 2A202603823 · Máy đo: 11th Gen Intel(R) Core(TM) i7-11600H @ 2.90GHz (6 cores / 12 threads), Microsoft Windows 11 Pro (10.0.26300), Python 3.12.10.

Mọi số liệu dưới đây đều trích trực tiếp từ các tệp trong `results/` và `results/before/`.

---

## Phần A: SLI, SLO và baseline

**A1. SLI đã chọn và lý do tách TTFT/TPOT:**
- **Availability SLI:** Tỷ lệ request hợp lệ trả về HTTP `200` (có dữ liệu phản hồi hoàn chỉnh) trên tổng số request nhận được; SLO cam kết trong `submission/slo.json` là **≥ 99%** trong cửa sổ **30 ngày** (`results/baseline.json`: `success_rate = 1.0`, `137/137` request trả `200`).
- **Latency SLI:** **TTFT (Time To First Token)** tại phân vị **p95 ≤ 800 ms** (`results/baseline.json`: `ttft_ms.p95 = 188.0 ms`, `meets_slo = true`).
- **Lý do tách TTFT và TPOT (Time Per Output Token):** LLM trả lời theo cơ chế streaming, gồm hai pha có đặc tính tài nguyên và trải nghiệm người dùng khác hẳn nhau:
  1. **TTFT (pha prefill + hàng đợi):** Đo thời gian từ lúc gửi request đến khi nhận token đầu tiên (`p50 = 140.0 ms`, `p95 = 188.0 ms` trong `results/baseline.json`). Nó quyết định cảm giác "phản hồi tức thì" của người dùng và nhạy cảm với hàng đợi/quá tải concurrency.
  2. **TPOT (pha decode):** Đo độ trễ trung bình giữa các token tiếp theo (`p50 = 8.58 ms`, `p95 = 9.06 ms` trong `results/baseline.json`), quyết định tốc độ đọc mượt mà.
  Nếu gộp thành một con số *total latency*, câu trả lời dài (nhiều output token) sẽ luôn có tổng thời gian lớn dù hệ thống rất khỏe, còn câu trả lời ngắn có thể che giấu tình trạng xếp hàng prefill kéo dài. Tách TTFT và TPOT giúp phát hiện chính xác nghẽn ở hàng đợi/prefill hay nghẽn ở decode.

**A2. p95 TTFT tự tính và so với `results/baseline.json`:**
- Dùng Python đọc 137 bản ghi từ `results/baseline.requests.jsonl`, trích danh sách `ttft_ms` và sắp xếp tăng dần (`n = 137`):
  - Theo công thức nearest-rank (`idx = ceil(0.95 * 137) - 1 = 130`): **`188.0 ms`**.
  - Theo công thức floor (`idx = int(0.95 * 136) = 129`): **`188.0 ms`**.
- So với `results/baseline.json` (`ttft_ms.p95 = 188.0 ms`): **khớp hoàn toàn (lệch 0.0 ms)**.

**A3. Error budget 30 ngày (SLO 99%):**
- Tỷ lệ lỗi cho phép: $1 - 0.99 = 0.01$ (1%).
- **Quy đổi ra số phút downtime tương đương:**
  $$30 \times 24 \times 60 \times 0.01 = 43{,}200 \times 0.01 = \mathbf{432\text{ phút}} \text{ (7 giờ 12 phút)}$$
- **Quy đổi ra số request lỗi ở tốc độ 300 req/phút:**
  - Tổng request trong 30 ngày: $43{,}200 \times 300 = 12{,}960{,}000$ request.
  - Số request lỗi cho phép: $12{,}960{,}000 \times 0.01 = \mathbf{129{,}600\text{ request lỗi}}$.

---

## Phần B: Resilience dưới chaos

**B1. Bảng trước/sau theo từng hook:**

| Thay đổi | `errors`: success / p95 / amp | `outage`: success / p95 / amp | `ratelimit`: success / p95 / amp |
|---|---|---|---|
| Starter (`results/before/chaos.json`) | `0.7681` / `172.0 ms` / `x1.0` | `0.0` / `None` / `x1.0` | `0.8519` / `187.0 ms` / `x1.0` |
| + `is_retryable`, `backoff_delay`, `max_attempts=3` | `1.0` / `219.0 ms` / `x1.29` | `0.0` / `None` / `x3.0` | `0.8642` / `532.0 ms` / `x1.383` |
| + `CircuitBreaker` (4 lỗi, reset 3s) + `fallback-small` (`cap=0.35s`) | `1.0` / `219.0 ms` / `x1.29` | `1.0` / `156.0 ms` / `x1.217` | `0.8642` / `813.0 ms` / `x1.469` |
| Final: tinh chỉnh `cap=0.25s` + Phần C (`results/chaos.json`) | **`1.0` / `234.0 ms` / `x1.29`** | **`1.0` / `141.0 ms` / `x1.217`** | **`0.8642` / `407.0 ms` / `x1.469`** |

*(Ghi chú: Ở kịch bản `outage`, khi chỉ bật retry mà chưa có circuit breaker + fallback, `amplification` vọt lên `x3.0` trong khi `success_rate = 0.0` — đúng hiện tượng retry storm. Sau khi thêm `CircuitBreaker` + `fallback-small`, `outage` đạt `success_rate = 1.0`, `p95 TTFT = 141.0 ms`, `amplification = 1.217`.)*

**B2. Status được retry và lý do:**
- **Retry:** `408` (Request Timeout), `429` (Too Many Requests), `500`, `502`, `503`, `504` (lỗi tạm thời phía server/provider hoặc giới hạn tốc độ tạm thời).
- **Không retry:** Các lỗi client `4xx` như `400` (Bad Request), `401` (Unauthorized), `403` (Forbidden), `404` (Not Found), `422` (Unprocessable Entity).
- **Tác hại khi retry lỗi `4xx`:** Lỗi `4xx` mang tính tất định (retry 10 lần vẫn lỗi 10 lần), nên retry chỉ làm tăng độ trễ phía người dùng, tiêu tốn decode slot/băng thông vô ích, gây khuếch đại tải (amplification) và dễ làm tràn rate limit chung của gateway.

**B3. Đánh đổi `retry-after` với TTFT ở `ratelimit`:**
- Trong `ratelimit`, provider cắt ITPM xuống 15k/key và trả `429` kèm header `retry-after`.
- Khi tôn trọng `retry-after` với trần `cap_s = 0.35 s`, `success_rate` đạt `0.8642` nhưng `p95 TTFT` vọt lên `813.0 ms` (vượt SLO 800 ms), khiến `good_rate` tụt xuống `0.8148`.
- Khi hạ trần backoff xuống **`cap_s = 0.25 s`** (`results/chaos.json`), ta giữ nguyên **`success_rate = 0.8642`** đồng thời kéo **`p95 TTFT` xuống `407.0 ms`** (< 800 ms), giúp **`good_rate` tăng lên `0.8642`** với `amplification = 1.469`. Đây là đánh đổi hợp lý: chấp nhận trả `429` sớm cho các request vượt hạn mức ITPM thay vì chờ quá lâu làm hỏng TTFT SLO của toàn bộ lưu lượng.

---

## Phần C: Công bằng giữa tenant và load shedding

**C1. Cách chọn `tenant_rate_per_s` và `tenant_burst`:**
- Provider `main-large` có **6 decode slot**, thời gian phục vụ trung bình đo từ `results/baseline.requests.jsonl` là `mean_total_ms = 400.71 ms` (~0.40 s) → capacity xấp xỉ $6 / 0.40 \approx 15\text{ req/s}$.
- Trong `fairness`, `shop` gửi 5 req/s và `noisy` spam 30 req/s; trong `baseline`, `shop` gửi 8 req/s (phân phối Poisson có burst ngắn).
- Chọn **`tenant_rate_per_s = 10.0`** và **`tenant_burst = 15`**:
  - Đủ rộng để lưu lượng hợp lệ (`shop` 5–8 req/s) không bị bóp nhầm (0 lỗi 429 ở `baseline`, `results/baseline.json`: `success_rate = 1.0`).
  - Giới hạn `noisy` ở mức ~10 req/s để tổng lưu lượng đi qua gateway (`5 + 10 = 15 req/s`) nằm trong ngưỡng capacity của provider, bảo vệ tenant `shop`.

**C2. Trả 503 sớm (fail fast) so với xếp hàng — số liệu `shop`/`noisy` trước và sau:**
- **Trước (`results/before/fairness.json`):** Không có rate limit và load shedding, request của `noisy` làm đầy hàng đợi provider:
  - `shop`: `good_rate = 0.1111`, `p95 TTFT = 9984.0 ms` (35 request trả 200 nhưng hầu hết quá hạn 800 ms, 1 request `504`).
  - `noisy`: `good_rate = 0.0656`, `p95 TTFT = 9875.0 ms`.
- **Sau (`results/fairness.json`):** Bật `TokenBucket` (`10 req/s`, `burst 15`) và `should_shed` (`max_inflight = 10`, hoặc `recent_p95_ttft_ms > 650 ms` khi `inflight >= 6`):
  - `shop`: **`good_rate = 0.9722`**, **`p95 TTFT = 250.0 ms`** (35 request `200`, 1 request `503`).
  - `noisy`: **`good_rate = 0.3377`**, **`p95 TTFT = 281.0 ms`** (103 `200`, 191 `429`, 11 `503`).
- **Lý do 503 sớm tốt hơn xếp hàng:** Khi hàng đợi vượt quá capacity, mỗi request mới xếp hàng không chỉ chắc chắn vi phạm TTFT SLO của chính nó mà còn kéo dài thời gian chờ của mọi request đến sau (hiệu ứng sụp đổ hàng đợi / queue buildup). Từ chối sớm bằng `503` giữ hàng đợi ngắn, bảo toàn TTFT dưới 800 ms cho các request được phục vụ.

**C3. Token bucket khi có 3 replica gateway và kiến trúc production:**
- Nếu chạy 3 replica gateway dùng `TokenBucket` in-memory độc lập, mỗi replica cấp `10 req/s` → một tenant có thể tiêu thụ tới **$3 \times 10 = 30\text{ req/s}$** (gấp 3 lần hạn mức thiết kế), làm sập provider phía sau. Ngoài ra, nếu load balancer chia tải không đều, một replica có thể bóp sớm trong khi replica khác vẫn dư token.
- **Bản production cần:**
  1. **Trạng thái tập trung nguyên tử:** Dùng **Redis + Lua script** (hoặc Redis Cell / Envoy Global Rate Limit) để thực hiện kiểm tra và trừ token nguyên tử (atomic) giữa mọi replica.
  2. **Giới hạn theo token LLM (TPM/ITPM/OTPM) thay vì chỉ theo RPM:** Trong dịch vụ LLM, một prompt 4,000 token tiêu tốn tài nguyên gấp nhiều lần prompt 50 token; cần kết hợp giới hạn theo *request/s* (bảo vệ concurrency/slot) và *tokens/phút* (bảo vệ compute/quota provider).

---

## Phần D: Capacity, đầu gối (knee), Little's Law

**D1. Đầu gối trước/sau và bảng `goodput_rps` theo `offered_rps`:**

| `offered_rps` | Starter `goodput_rps` (`results/before/ramp.csv`) | Starter `p95 TTFT` | Final `goodput_rps` (`results/ramp.csv`) | Final `p95 TTFT` |
|---:|---:|---:|---:|---:|
| 4 | 3.50 | 172.0 ms | 3.50 | 171.0 ms |
| 8 | 6.33 | 188.0 ms | 6.33 | 172.0 ms |
| 12 | 11.83 | 453.0 ms | 11.50 | 328.0 ms |
| 16 | **16.00** | 829.0 ms | **16.17** | 359.0 ms |
| 20 | 7.00 | 1703.0 ms | 15.67 | 391.0 ms |
| 24 | 6.17 | 3469.0 ms | 16.00 | 422.0 ms |
| 28 | 3.17 | 5234.0 ms | **16.50** | **422.0 ms** |

- **Trước khi sửa (`results/before/ramp.csv`):** Đầu gối nằm ở khoảng **12–16 req/s** (`16 req/s` đã vượt SLO với `p95 TTFT = 829.0 ms`). Vượt qua đầu gối, goodput sụp đổ nghiêm trọng từ `16.0` xuống chỉ còn **`3.17 req/s`** ở `28 req/s` (`p95 TTFT = 5234.0 ms`).
- **Sau khi sửa (`results/ramp.csv`, `results/ramp_meta.json`):** Nhờ `should_shed` (`max_inflight = 10`), khi tải tăng vượt đầu gối (`16–28 req/s`), **goodput giữ phẳng quanh `15.67–16.50 req/s`** và **`p95 TTFT` luôn ≤ `422.0 ms`** (< 800 ms). Tại `28 req/s`, `goodput = 16.50 req/s` đạt **100% `max_goodput_rps`** (`16.5` trong `results/ramp_meta.json`, vượt yêu cầu ≥ 80%).

**D2. Kiểm chứng định luật Little ($L = \lambda \cdot W$):**
- Provider `main-large` có $L = 6$ decode slot đồng thời.
- Thời gian phục vụ trung bình mỗi request đo từ `results/baseline.requests.jsonl`: $W = 400.71\text{ ms} \approx 0.401\text{ s}$.
- Thông lượng tối đa lý thuyết theo định luật Little:
  $$\lambda_{\max} = \frac{L}{W} = \frac{6}{0.40071} \approx \mathbf{14.97\text{ req/s}}$$
- So với `max_goodput_rps = 16.5 req/s` (`results/ramp_meta.json`): rất sát với lý thuyết (~15 req/s); chênh lệch nhỏ (~10%) do độ dài prompt/output ngẫu nhiên theo phân phối từng bước đo 6 giây và dao động thời gian sinh token.

**D3. Số replica cần thiết cho 60 req/s trong SLO và giả định:**
- **Giả định:**
  - Phân bố kích thước prompt/output giữ nguyên như `baseline` ($W \approx 0.40\text{ s}$).
  - Để đảm bảo `p95 TTFT ≤ 800 ms` và `availability ≥ 99%` dưới lưu lượng Poisson (có burst), chỉ nên vận hành mỗi replica provider ở mức **70–75% công suất đỉnh** (khoảng **11–12 req/s/replica**, tương ứng bậc `12 req/s` trong `results/ramp.csv` nơi `p95 TTFT = 328.0 ms`).
  - Áp dụng quy tắc **N+1 (hoặc N+2)** để chịu lỗi khi 1 replica chết hoặc đang rolling deploy.
- **Tính toán:**
  - Số replica provider tối thiểu cho tải 60 req/s: $\lceil 60 / 12 \rceil = 5$ replica.
  - Cộng dự phòng N+1: **6 replica provider** (tối ưu hơn là **7 replica** nếu cần headroom cho failover/burst 20%).
  - **Gateway:** Tối thiểu **2–3 replica** phía sau load balancer (chủ yếu để đảm bảo HA, vì gateway I/O-bound nhẹ hơn nhiều so với GPU decode), dùng **Redis** chung cho token bucket.

---

## Phần E: Cảnh báo burn-rate, runbook, postmortem

**E1. Ngưỡng burn-rate và % error budget tiêu thụ (`submission/alerts.json`, `results/alerts.json`):**

| Rule | Severity | Cửa sổ dài / ngắn | Burn rate | % budget 30 ngày tiêu trong cửa sổ dài | Kết quả mô phỏng (`results/alerts.json`) |
|---|---|---|---:|---:|---|
| `fast-burn-1h-5m` | `page` | 60m / 5m | `14.4×` | $14.4 \times \frac{1}{720} = \mathbf{2.0\%}$ | Bắt `fast_burn` sau 34m (`fast_burn_paged: true`), `noise: 0` |
| `slow-burn-6h-30m` | `page` | 360m / 30m | `6.0×` | $6.0 \times \frac{6}{720} = \mathbf{5.0\%}$ | Bắt `slow_burn` sau 273m (`slow_burn_paged: true`), `noise: 0` |
| `chronic-burn-3d-6h` | `ticket` | 4320m / 360m | `1.0×` | $1.0 \times \frac{72}{720} = \mathbf{10.0\%}$ | Bắt `chronic` (`chronic_ticketed: true`, `chronic_paged: false`), `noise: 0` |

- Sự cố `blip` (3 phút, `error_ratio = 0.30`, tiêu `0.29%` budget) **không** gây page (`blip_paged: false`), tổng `noise_pages = 0`.

**E2. Runbook cho cảnh báo `fast-burn-1h-5m` (`page`):**
1. **Triệu chứng:** Cảnh báo `fast-burn-1h-5m` kích hoạt (burn rate > 14.4× ở cả cửa sổ 1h và 5m — tương đương error rate > 14.4%, tiêu ≥ 2% budget 30 ngày trong 1 giờ).
2. **Kiểm tra dashboard & log (các field trong `*.requests.jsonl` và `*.spans.jsonl`):**
   - Phân nhóm theo `status` (`503`, `429`, `504`) và `reason` để phân biệt lỗi provider, rate-limit hay load shedding.
   - Kiểm tra `model`, `fallback`, `attempts` (và span attributes `gen_ai.request.model`, `gen_ai.response.model`, `http.response.status_code`, `app.attempts`) xem `main-large` có đang chết hoặc retry tăng đột biến không.
   - Kiểm tra `tenant` (`app.tenant`) và `ttft_ms` xem có tenant ồn ào gây nghẽn hàng đợi không.
3. **Các bước giảm thiểu theo thứ tự ưu tiên:**
   - **Bước 1 (Provider outage / lỗi 5xx cao):** Xác nhận `CircuitBreaker` đã mở; nếu chưa, cưỡng bức chuyển traffic sang `fallback-small` (`CONFIG["fallback_model"]`).
   - **Bước 2 (429 / ITPM provider):** Giảm `max_attempts` tạm thời để tránh amplification, đồng thời bật route một phần lưu lượng sang `fallback-small` hoặc key dự phòng.
   - **Bước 3 (Noisy neighbor / TTFT tăng vọt):** Siết `tenant_rate_per_s` / `tenant_burst` cho tenant gây ồn và hạ `max_inflight` để giữ `p95 TTFT ≤ 800 ms` cho các tenant còn lại.
4. **Điều kiện escalate:** Sau 15 phút giảm thiểu mà burn rate cửa sổ 5 phút vẫn > 14.4×, hoặc cả `main-large` lẫn `fallback-small` đều lỗi → escalate lên Incident Commander và liên hệ nhà cung cấp LLM.
5. **Điều kiện đóng sự cố:** Burn rate cửa sổ 5 phút giảm về < 1× liên tục trong 30 phút, `p95 TTFT ≤ 800 ms`, `success_rate ≥ 99%`, và đã mở ticket viết postmortem.

**E3. Postmortem không đổ lỗi (Blameless Postmortem) — Sự cố `fast_burn`:**
- **Tóm tắt:** Vào phút `7800` của chu kỳ 30 ngày (`results/alerts.json`), dịch vụ `cskh-agent-gateway` gặp sự cố `fast_burn` kéo dài **60 phút** với tỷ lệ lỗi **`25%`** (`error_ratio = 0.25`), kích hoạt cảnh báo `fast-burn-1h-5m` sau **34 phút**.
- **Tác động:** Tiêu thụ **`4.66%` error budget 30 ngày** (`budget_consumed = 0.0466` trong `results/alerts.json`), ảnh hưởng trực tiếp tới khả năng trả lời tự động của các tenant CSKH trong khung giờ sự cố.
- **Timeline:**
  - `T+0m` (phút 7800): Tỷ lệ lỗi tăng đột ngột lên 25% do provider suy giảm/mất ổn định.
  - `T+34m` (phút 7834): Luật `fast-burn-1h-5m` vượt ngưỡng 14.4× ở cả cửa sổ 1h và 5m → gửi `page` tới on-call SRE.
  - `T+38m`: On-call kiểm tra log `status`, `model`, `attempts`, xác nhận lỗi tập trung ở `main-large` và kích hoạt chuyển lưu lượng sang `fallback-small`.
  - `T+60m` (phút 7860): Tỷ lệ lỗi trở về nền bình thường; theo dõi ổn định 30 phút và đóng sự cố.
- **Nguyên nhân gốc giả định:** Model chính `main-large` gặp lỗi 503 cục bộ kéo dài; dù hệ thống có retry, một phần request vẫn thất bại vượt ngưỡng SLO trước khi chuyển hoàn toàn sang fallback.
- **Điều làm tốt:** Cảnh báo đa cửa sổ `fast-burn-1h-5m` bắt trúng sự cố mà không tạo cảnh báo giả (`noise_pages = 0`, không báo nhầm `blip`); runbook giúp khoanh vùng nhanh theo `model` và `status`.
- **Điều cần cải thiện:** Thời gian phát hiện 34 phút có thể rút ngắn thêm nếu bổ sung dashboard theo dõi tỷ lệ `fallback_share` và `503` theo thời gian thực; cần tự động hóa cảnh báo khi `CircuitBreaker` mở quá 2 phút.
- **Action items:**
  1. *(SRE On-call — hạn +3 ngày):* Thêm metric & cảnh báo `warning` khi `fallback_share > 0.2` trong 5 phút để phát hiện sớm trước khi cạn 2% budget.
  2. *(Platform Team — hạn +7 ngày):* Di chuyển `TokenBucket` sang Redis + Lua để sẵn sàng scale nhiều replica gateway.
  3. *(Backend Team — hạn +10 ngày):* Bổ sung chaos test định kỳ (game day) kiểm tra failover từ `main-large` sang `fallback-small` dưới tải 20 req/s.

---

## Ghi chú dùng AI

- **Công cụ đã dùng:** Antigravity (Gemini) hỗ trợ giải thích khái niệm SRE, cài đặt các hook trong `submission/policy.py`, thiết kế bộ luật cảnh báo trong `submission/alerts.json` và biên tập `submission/REPORT.md`.
- **Cách kiểm chứng:** Tự chạy toàn bộ lệnh đo thực tế trên máy (`py check_setup.py`, `py lab.py baseline/chaos/fairness/ramp/burn/all`), đối chiếu từng con số trong báo cáo với các tệp JSON/CSV trong `results/` và `results/before/`, tự viết script Python kiểm tra lại p95 TTFT từ `results/baseline.requests.jsonl`, và kiểm tra hình thức bằng `py -m labkit`.
