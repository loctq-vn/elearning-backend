# 10 — Đặc Tả Kiến Trúc Backend (Backend Architecture Specification)

> **Dự án:** Nền tảng học trực tuyến thông minh tích hợp AI Trợ giảng tương tác theo ngữ cảnh bài giảng.
> **Phiên bản tài liệu:** 2.2 — Kế thừa phiên bản 2.1, chuyển Cloud stack chính thức sang AWS (EC2, RDS PostgreSQL + pgvector, S3, CloudFront) và bổ sung kiến trúc triển khai vật lý.
> **Nguồn tham chiếu:** `00_SYSTEM_BUSINESS_ANALYSIS.md` [Confirmed], `02_Use_Case_Specification.md` [Confirmed], `08_FE_BE_Data_Contract.md` [Confirmed], `09_BE_Database_Schema.md`.
> **Quy ước trạng thái:** `[Confirmed]`, `[Derived / Proposed]`, `[Dự kiến — Chưa cam kết chính thức]`, `[TBD]` được sử dụng như đã thống nhất toàn hệ thống.

---

## 1. Mục Đích, Phạm Vi Và Đối Tượng Sử Dụng

### 1.1 Mục đích

Tài liệu này mô tả kiến trúc Backend của hệ thống ở mức đủ chi tiết để một nhà phát triển có thể hiểu Backend được tổ chức thành những tầng nào, mỗi tầng chịu trách nhiệm gì, một yêu cầu đi qua hệ thống như thế nào, các mô-đun nghiệp vụ được phân chia ra sao, các công việc nền vận hành thế nào và Backend tích hợp với lưu trữ, trí tuệ nhân tạo và thanh toán bằng cơ chế gì.

Tài liệu giữ nguyên các quyết định kiến trúc đã có trong phiên bản trước, đồng thời bổ sung diễn giải về phạm vi trách nhiệm, đầu vào, đầu ra, quy tắc nghiệp vụ, trạng thái và xử lý lỗi nhằm làm rõ trách nhiệm và quan hệ giữa các thành phần.

### 1.2 Phạm vi

Phạm vi bao gồm ngăn xếp công nghệ, sơ đồ tổng thể, trách nhiệm từng tầng, cấu trúc mô-đun và thư mục, vòng đời yêu cầu, xác thực và phân quyền, công việc nền, kiến trúc lưu trữ, tích hợp trí tuệ nhân tạo, tích hợp thanh toán dự kiến và xử lý lỗi. Tài liệu không chứa mã nguồn triển khai và không thay đổi công nghệ đã chốt.

### 1.3 Đối tượng sử dụng

Nhà phát triển Backend, người phụ trách tích hợp trí tuệ nhân tạo và pipeline video, người quản trị cơ sở dữ liệu và kiểm thử viên tích hợp hệ thống.

---

## 2. Tổng Quan Kiến Trúc

Hệ thống Backend được tổ chức theo mô hình phân tầng kết hợp với xử lý bất đồng bộ cho các tác vụ nặng `[Derived / Proposed]`. Hai ứng dụng khách là ứng dụng di động Android dành cho học viên `[Confirmed]` và trang quản trị web dành cho quản trị viên `[Confirmed]` đều giao tiếp với cùng một tầng giao diện lập trình ứng dụng (API) được xây dựng trên nền tảng FastAPI.

Tầng API chịu trách nhiệm tiếp nhận yêu cầu, kiểm tra xác thực, kiểm tra phân quyền, kiểm tra tính hợp lệ của dữ liệu và điều phối sang tầng dịch vụ nghiệp vụ. Tầng dịch vụ thực thi các quy tắc kinh doanh như điều kiện xuất bản khóa học, điều kiện ghi danh, kiểm soát phạm vi trả lời của trí tuệ nhân tạo và tính điểm bài tập. Tầng kho dữ liệu chịu trách nhiệm truy cập PostgreSQL và pgvector. Các tác vụ tải lên, chuyển mã, phiên âm và lập chỉ mục véc-tơ được tách sang worker chạy nền để không chặn yêu cầu tương tác. Các tích hợp bên ngoài gồm lưu trữ đối tượng, nhà cung cấp mô hình trí tuệ nhân tạo, cổng thanh toán PayOS và dịch vụ thư điện tử được truy cập thông qua các bộ điều hợp biên có ranh giới rõ ràng.

---

## 3. Ngăn Xếp Công Nghệ (Technology Stack)

### 3.0 Cloud Stack chính thức (đã chốt)

Cloud stack của dự án đã được chốt thống nhất trên toàn bộ tài liệu ở giai đoạn hiện tại, không còn mô tả theo dạng nhiều lựa chọn `[Confirmed — Chốt nội bộ]`:

| Thành phần | Công nghệ chốt |
|---|---|
| Máy chủ ứng dụng | Amazon EC2 |
| Cơ sở dữ liệu & véc-tơ | Amazon RDS for PostgreSQL + pgvector |
| Lưu trữ đối tượng | Amazon S3 |
| CDN phân phối nội dung | Amazon CloudFront |
| Backend API | Python FastAPI trên EC2 |
| Xử lý nền | Worker chạy trên EC2 (pipeline video/AI) |
| Chuyển mã video | FFmpeg + ffprobe (tự mã hóa HLS) |
| Nhận dạng giọng nói | Whisper |
| Mô hình nhúng | Gemini `gemini-embedding-2` (1536 chiều qua `outputDimensionality=1536`, phiên bản v1) |
| Mô hình ngôn ngữ | `gemini-3.5-flash-lite` (chính), `gemini-3.5-flash` (dự phòng) |
| Thanh toán | PayOS (VietQR, webhook HMAC) |

Pipeline xử lý chính được mô tả thống nhất theo luồng:

```text
Client → EC2/FastAPI → RDS PostgreSQL/pgvector + S3 → EC2 Worker → FFmpeg/Whisper/Embedding/LLM
```

Quy định đi kèm cloud stack chốt:

- Amazon EC2 là máy chủ chính chạy FastAPI và worker xử lý pipeline video/AI.
- Amazon RDS for PostgreSQL + pgvector là cơ sở dữ liệu chính thức; dữ liệu quan hệ và véc-tơ không lưu trên EC2.
- Amazon S3 là object storage chính thức cho video thô, HLS, ảnh thu nhỏ và ảnh đại diện. Amazon CloudFront là lớp CDN phân phối HLS và các tài nguyên cần phục vụ cho client.
- Không sử dụng cơ sở dữ liệu hoặc object storage bền vững cục bộ trên EC2; thư mục tạm trên EC2 chỉ phục vụ xử lý trung gian như FFmpeg/Whisper và có thể xóa sau khi hoàn tất.
- Mọi truy cập object storage đi qua Storage Adapter; business logic không phụ thuộc trực tiếp vào SDK nhà cung cấp.

### 3.1 Tầng giao diện lập trình ứng dụng

Backend sử dụng Python với FastAPI cho tầng API, Pydantic v2 cho kiểm tra dữ liệu, SQLAlchemy 2.0 cho truy cập cơ sở dữ liệu và Alembic cho di trú lược đồ `[Derived / Proposed]`. Lựa chọn này phù hợp với yêu cầu triển khai nhanh, kiểm tra kiểu dữ liệu khớp với hợp đồng `08` và quản lý phiên bản lược đồ có thể quay lui.

### 3.2 Cơ sở dữ liệu và lưu trữ

PostgreSQL kết hợp pgvector là cơ sở dữ liệu chính, triển khai quản trị trên Amazon RDS for PostgreSQL `[Confirmed — Chốt nội bộ]`. Tệp video, luồng HLS, ảnh thu nhỏ và ảnh đại diện lưu trên Amazon S3, phân phối nội dung qua Amazon CloudFront `[Confirmed — Chốt nội bộ]`. Không có lưu trữ object bền vững cục bộ; mọi môi trường dev/test/prod sử dụng RDS và S3 trên AWS. Mọi thao tác lưu trữ đi qua Storage Adapter và cấu hình endpoint/bucket qua biến môi trường.

### 3.3 Xử lý video và tải lên

FFmpeg tự triển khai chịu trách nhiệm chuyển mã video sang HLS đa độ phân giải, kèm ffprobe kiểm tra thông tin media `[Derived / Proposed]`. Tải lên sử dụng hai cơ chế gồm tải lên nhiều phần, trong đó mỗi yêu cầu tối đa dưới 200MB cho tệp nhỏ `[Confirmed]`, và tải lên có thể tiếp tục cho tệp dung lượng lớn, trong đó toàn bộ video hoàn chỉnh tối đa 5GB `[Confirmed — Chốt theo hợp đồng 08]`. Video vượt 200MB được cắt thành nhiều phần, mỗi phần dưới 200MB, gửi lần lượt và tiếp tục từ phần còn thiếu khi mất mạng. Video vượt 5GB bị từ chối với lỗi dung lượng quá lớn. Quyết định tự mã hóa bằng FFmpeg, không dùng dịch vụ Stream tính phí nhằm kiểm soát chi phí `[Confirmed — Chốt nội bộ]`.

### 3.4 Trí tuệ nhân tạo

Phiên âm sử dụng Whisper với ngôn ngữ tiếng Việt `[Confirmed]`. Tạo véc-tơ nhúng sử dụng mô hình Gemini `gemini-embedding-2` phiên bản v1 với 1536 chiều (`outputDimensionality=1536`) và độ đo cosine `[Derived / Proposed]`. Mô hình ngôn ngữ chính là `gemini-3.5-flash-lite`, mô hình dự phòng là `gemini-3.5-flash` `[Confirmed]`. Thời gian chờ gọi mô hình là 30 giây `[Derived / Proposed]`. Hỗ trợ pool nhiều Gemini API key có cooldown và failover tự động khi gặp HTTP 429/503 tại tầng AI Adapter.

### 3.5 Thanh toán, công việc nền, xác thực và quan sát

Thanh toán qua PayOS với mã VietQR và webhook xác nhận là hạng mục dự kiến `[Dự kiến — Chưa cam kết chính thức]`. Công việc nền ở giai đoạn tối thiểu dùng tác vụ nền của FastAPI kết hợp với theo dõi trạng thái qua API, khi mở rộng dùng Celery với Redis `[Derived / Proposed]`. Xác thực dùng JWT với token truy cập 900 giây `[Confirmed]`, token làm mới 7 ngày cho di động và 24 giờ cho quản trị viên `[Derived / Proposed]`, OTP qua email hiệu lực 300 giây `[Confirmed]`. Quan sát hệ thống dùng nhật ký JSON kèm định danh yêu cầu `[Derived / Proposed]`, các công cụ Prometheus và Sentry thuộc phạm vi giai đoạn 2 theo mục quyết định đã chốt `[TBD]`.

---

## 4. Sơ Đồ Kiến Trúc Tổng Thể

```mermaid
flowchart LR
    APP["Ứng dụng Android Kotlin với ExoPlayer"] --> EC2["Amazon EC2"]
    WEB["Trang quản trị Next.js"] --> EC2
    EC2 --> API["Tầng API FastAPI"]
    API --> MW["Phần mềm trung gian Xác thực Phân quyền"]
    MW --> SVC["Tầng dịch vụ nghiệp vụ"]
    SVC --> REPO["Tầng kho dữ liệu"]
    REPO --> DB[("Amazon RDS for PostgreSQL + pgvector")]
    SVC --> STORE[("Amazon S3 (Storage Adapter)")]
    STORE --> CDN["Amazon CloudFront"]
    CDN --> APP
    EC2 --> WORKER["EC2 Worker"]
    WORKER --> DB
    WORKER --> STORE
    WORKER --> FFMPEG["FFmpeg + ffprobe"]
    WORKER --> WHISPER["Whisper"]
    SVC --> AI["Bộ điều hợp Nhúng / LLM"]
    SVC --> PAYOS["Cổng thanh toán PayOS Dự kiến"]
    SVC --> MAIL["Dịch vụ thư điện tử OTP"]
```

Sơ đồ trên phản ánh đúng luồng phụ thuộc: máy khách chỉ gọi API, API đi qua phần mềm trung gian rồi tới dịch vụ, dịch vụ gọi kho dữ liệu (Amazon RDS for PostgreSQL + pgvector) và các tích hợp biên qua bộ điều hợp, worker chạy nền cập nhật cơ sở dữ liệu và lưu trữ Amazon S3. Pipeline xử lý chính được mô tả thống nhất: Client → EC2/FastAPI → RDS PostgreSQL/pgvector + S3 → EC2 Worker → FFmpeg/Whisper/Embedding/LLM `[Confirmed — Chốt nội bộ]`.


### 4.1 Sơ Đồ Triển Khai Vật Lý

Phương án triển khai MVP sử dụng một Amazon EC2 để chạy đồng thời FastAPI và Worker. Amazon RDS for PostgreSQL + pgvector được triển khai tách khỏi EC2 để lưu dữ liệu quan hệ và véc-tơ. Amazon S3 lưu video thô, HLS, thumbnail và avatar. Amazon CloudFront phân phối HLS và tài nguyên từ S3 tới client.

```mermaid
flowchart TB
    CLIENT["Android App / Web Admin"]
    EC2["Amazon EC2\nFastAPI + Worker\nFFmpeg + Whisper"]
    RDS["Amazon RDS\nPostgreSQL + pgvector"]
    S3["Amazon S3\nRaw Video + HLS + Thumbnail + Avatar"]
    CF["Amazon CloudFront"]

    CLIENT -->|HTTPS API| EC2
    EC2 -->|PostgreSQL| RDS
    EC2 -->|S3 API + IAM Role| S3
    S3 --> CF
    CF --> CLIENT
```

EC2 là nơi thực thi API và pipeline nền; FFmpeg, ffprobe và Whisper chạy trên chính worker. Tệp âm thanh trung gian hoặc tệp xử lý tạm thời có thể nằm trên ổ đĩa tạm của EC2 trong thời gian xử lý và phải được dọn sau khi hoàn tất.

---

## 5. Trách Nhiệm Từng Tầng (Layer Responsibilities)

### 5.1 Tầng bộ định tuyến API

Trách nhiệm gồm tiếp nhận yêu cầu HTTP, kiểm tra tính hợp lệ của dữ liệu bằng Pydantic khớp tên trường trong hợp đồng `08`, áp dụng phân trang chung và đối chiếu mã lỗi `[Confirmed]`. Tầng này không chứa quy tắc nghiệp vụ phức tạp, không truy cập trực tiếp cơ sở dữ liệu và không gọi trực tiếp nhà cung cấp AI. Đầu vào là yêu cầu từ máy khách, đầu ra là phản hồi chuẩn hoặc lỗi có mã.

### 5.2 Tầng phần mềm trung gian

Trách nhiệm gồm xác minh token Bearer, tải thông tin người dùng, kiểm tra tài khoản bị khóa và chưa xác minh, kiểm tra vai trò quản trị viên cho các đường dẫn quản trị và kiểm tra ghi danh cho các tài nguyên bài giảng, AI, bài tập và ghi chú `[Confirmed]`. Khi thiếu quyền ghi danh, hệ thống trả về lỗi thiếu quyền ghi danh với mã 403. Tầng này không thực thi logic nghiệp vụ chi tiết.

### 5.3 Tầng dịch vụ nghiệp vụ

Đây là nơi thực thi các quy tắc BR-06 về xuất bản, BR-12 về tiếp tục học, BR-13 về chấm điểm tự động, BR-10 và BR-11 về kiểm soát phạm vi AI, BR-16 về hết hạn thanh toán, BR-17 về bắt buộc chọn giảng viên khi xuất bản và BR-08 về phiên bản cùng lập chỉ mục lại `[Confirmed]`. Tầng dịch vụ điều phối kho dữ liệu, worker và bộ điều hợp, đảm bảo tính nhất quán nghiệp vụ. Tầng này không trực tiếp tạo câu lệnh SQL chi tiết và không phụ thuộc vào nhà cung cấp cụ thể.

### 5.4 Tầng kho dữ liệu

Trách nhiệm gồm các thao tác tạo, đọc, cập nhật và xóa trên các bảng đã mô tả trong tài liệu `09`, cùng các giao dịch đảm bảo thanh toán thành công thì kích hoạt ghi danh, nộp bài thì chấm điểm và chỉnh sửa transcript thì tăng phiên bản `[Derived / Proposed]`. Tầng này không chứa quy tắc nghiệp vụ và không gọi API bên ngoài.

### 5.5 Worker và bộ điều hợp

Worker chịu trách nhiệm xử lý tải lên, chuyển mã HLS, phiên âm, lập chỉ mục, lập chỉ mục lại và hết hạn đơn hàng, kèm theo dõi tiến độ và thử lại `[Confirmed — Chốt theo hợp đồng 08]`. Bộ điều hợp AI bọc các nhà cung cấp với thời gian chờ 30 giây và ánh xạ lỗi 502, 503, 504 `[Derived / Proposed]`. Tích hợp thanh toán, thư điện tử và lưu trữ đều đi qua bộ điều hợp biên để dễ thay thế đầu cung cấp.

### 5.6 Ranh giới giao dịch nghiệp vụ

Ranh giới giao dịch được đặt tại tầng dịch vụ nghiệp vụ, còn tầng kho dữ liệu chỉ nhận phiên làm việc cơ sở dữ liệu hiện hành và thực thi thao tác dữ liệu cụ thể `[Derived / Proposed]`. Mỗi yêu cầu ghi dữ liệu chỉ được commit sau khi toàn bộ quy tắc nghiệp vụ liên quan đã thành công; khi một bước thất bại, giao dịch rollback và tầng API trả lỗi theo hợp đồng `08`.

Các luồng bắt buộc có giao dịch nguyên tử gồm: xác minh OTP đăng ký và chuyển tài khoản sang đã xác minh; tạo ghi danh miễn phí; webhook PayOS chuyển đơn sang `paid` và tạo ghi danh; nộp bài, lưu câu trả lời và chấm điểm tự động; chỉnh sửa transcript, tăng phiên bản và tạo yêu cầu lập chỉ mục lại; retry pipeline step, đặt lại trạng thái bước và ghi nhận số lần thử. Những thao tác gọi dịch vụ ngoài như gửi email, gọi AI, tạo mã QR hoặc lưu tệp lên object storage không được giữ giao dịch database mở trong lúc chờ phản hồi mạng. Với các thao tác cần phối hợp giữa database và dịch vụ ngoài, hệ thống ghi trạng thái trung gian trước, sau đó worker hoặc bộ điều hợp cập nhật kết quả bằng thao tác idempotent.

---

## 6. Cấu Trúc Mô-Đun Và Thư Mục

### 6.1 Các mô-đun nghiệp vụ

Backend được chia thành các mô-đun nghiệp vụ sau, mỗi mô-đun sở hữu một nhóm bảng và bốn thành phần `router.py`, `schemas.py`, `service.py`, `repository.py`: `auth` (xác thực), `users` (hồ sơ người dùng), `instructors` (hồ sơ giảng viên — master data do admin quản lý), `categories` (danh mục), `courses` (khóa học), `lessons` (chương và bài giảng), `videos` (video và pipeline), `transcripts` (phụ đề), `ai` (hỏi đáp, tóm tắt, chunk và véc-tơ), `questions` (ngân hàng câu hỏi), `exams` (đề thi và lần làm bài), `notes` (ghi chú), `progress` (tiến độ và ghi danh), `orders` (đơn hàng), `notifications` (thông báo), `analytics` (báo cáo thống kê) cùng mô-đun dùng chung `[Derived / Proposed]`.

Ngoại lệ được ghi nhận rõ: mô-đun `analytics` được phép **truy vấn đọc trực tiếp** các bảng phục vụ thống kê (`enrollments`, `lesson_progress`, `exercise_attempts`, `ai_qa_logs`, `orders`) vì đây là truy vấn tổng hợp chỉ đọc, không ghi dữ liệu và không tạo phụ thuộc vòng giữa các mô-đun. Mọi mô-đun khác vẫn phải tuân thủ quy tắc không truy cập bảng của mô-đun khác `[Derived / Proposed]`.

### 6.2 Bố cục thư mục đề xuất

Bố cục gồm điểm khởi động ứng dụng, cấu hình, bảo mật, phụ thuộc dùng chung, giới hạn tần suất, lưu trữ và thư điện tử ở tầng lõi. Mỗi mô-đun nghiệp vụ có bốn thành phần tương ứng. Thư mục worker chứa các tác vụ tải lên, chuyển mã, phiên âm, lập chỉ mục, lập chỉ mục lại và hết hạn đơn hàng. Thư mục bộ điều hợp AI chứa các trình bọc Whisper, nhúng, mô hình ngôn ngữ và mẫu nhắc. Thư mục cơ sở dữ liệu chứa khai báo nền, phiên làm việc, mô hình và tập lệnh di trú. Môi trường phát triển có thể chạy API/worker cục bộ và kết nối tới RDS + S3 trên AWS; môi trường triển khai chính thức chạy FastAPI và worker trên EC2, không sử dụng database hoặc object storage bền vững cục bộ. Redis từ xa dành cho giai đoạn mở rộng `[Derived / Proposed]`.

Ví dụ bố cục triển khai:

```text
app/
  main.py
  core/
    config.py
    security.py
    permissions.py
    rate_limit.py
    errors.py
  db/
    session.py
    models/
    migrations/
  modules/
    auth/
      router.py
      schemas.py
      service.py
      repository.py
    users/
    instructors/
    categories/
    courses/
    lessons/
    videos/
    transcripts/
    ai/
    questions/
    exams/
    notes/
    progress/
    orders/
    notifications/
    analytics/
  workers/
    video_pipeline.py
    reindex.py
    order_expiry.py
  adapters/
    storage.py
    mailer.py
    payos.py
    ai/
      whisper.py
      embeddings.py
      llm.py
      prompts/
```

### 6.3 Quy tắc phụ thuộc giữa các mô-đun

Luồng phụ thuộc chuẩn là `router -> service -> repository -> database`; router không gọi trực tiếp repository, repository không gọi service, và repository không gọi dịch vụ ngoài `[Derived / Proposed]`. Các module nghiệp vụ không truy cập bảng của module khác bằng câu lệnh tùy ý; khi cần dữ liệu liên module, service điều phối qua repository chuyên trách hoặc qua một truy vấn đọc được đặt trong module sở hữu dữ liệu. Bộ điều hợp lưu trữ, PayOS, email và AI chỉ được gọi từ service hoặc worker, không gọi từ router.

Mọi schema request/response dùng Pydantic và giữ tên trường đúng hợp đồng `08`. Model SQLAlchemy phản ánh lược đồ trong tài liệu `09`; thay đổi lược đồ phải đi qua Alembic, không sửa thủ công database. Các hằng số dùng chung như mã lỗi, vai trò, trạng thái pipeline và trạng thái đơn hàng đặt trong `core` hoặc enum trung tâm để tránh mỗi module tự định nghĩa một biến thể riêng.

---

## 7. Vòng Đời Yêu Cầu (Request Lifecycle)

Một yêu cầu điển hình đi qua các bước gồm máy khách gửi tới bộ định tuyến, kiểm tra xác thực, kiểm tra phân quyền, kiểm tra tính hợp lệ của dữ liệu, thực thi dịch vụ nghiệp vụ, truy cập kho dữ liệu và cơ sở dữ liệu, sau đó trả phản hồi chuẩn `[Derived / Proposed]`.

```mermaid
sequenceDiagram
    participant Client as "Máy khách"
    participant Router as "Bộ định tuyến"
    participant Auth as "Xác thực Phân quyền"
    participant Service as "Dịch vụ"
    participant Repo as "Kho dữ liệu"
    participant DB as "Amazon RDS PostgreSQL + pgvector"
    Client->>Router: "Gửi yêu cầu HTTP"
    Router->>Auth: "Kiểm tra Bearer vai trò ghi danh"
    Auth-->>Router: "Người dùng hợp lệ"
    Router->>Service: "Điều phối nghiệp vụ"
    Service->>Repo: "Truy cập dữ liệu"
    Repo->>DB: "Đọc ghi giao dịch"
    DB-->>Repo: "Kết quả"
    Repo-->>Service: "Thực thể"
    Service-->>Router: "Kết quả nghiệp vụ"
    Router-->>Client: "Phản hồi chuẩn hoặc lỗi có mã"
```

### 7.1 Luồng xem video

Học viên lấy danh sách khóa học, lấy chi tiết bài giảng gồm đường dẫn phát, phụ đề và chương, sau đó trình phát tải luồng HLS qua Amazon CloudFront và gửi vị trí xem mỗi 5 đến 10 giây `[Confirmed]`. Backend kiểm tra bài học thử hoặc quyền ghi danh trước khi trả đường dẫn phát.

### 7.2 Luồng hỏi đáp AI

Học viên gửi câu hỏi kèm mốc thời gian, Backend kiểm tra ghi danh, trạng thái video, độ dài câu hỏi và hạn mức ngày, sau đó tạo véc-tơ câu hỏi cùng phiên bản hiệu lực, truy xuất Top-K trong phạm vi bài giảng, xây dựng mẫu nhắc có kiểm soát phạm vi, gọi mô hình ngôn ngữ, lưu nhật ký và trả lời kèm nguồn trích dẫn `[Confirmed]`.

### 7.3 Luồng tải lên và thanh toán

Quản trị viên khởi tạo tải lên, Backend tạo bản ghi video và bốn bước pipeline gồm tải lên, chuyển mã, phiên âm và lập chỉ mục, worker xử lý nền và máy khách theo dõi trạng thái qua API cho tới khi hoàn tất hoặc thử lại từng bước `[Confirmed]`. Video vượt 200MB được cắt thành nhiều phần, mỗi phần dưới 200MB, gửi lần lượt qua giao thức tải lên có thể tiếp tục, toàn bộ video tối đa 5GB `[Confirmed — Chốt theo hợp đồng 08]`. Thanh toán dự kiến tạo đơn hàng và mã QR, máy khách theo dõi trạng thái, webhook xác nhận sẽ kích hoạt ghi danh và công việc nền sẽ hết hạn đơn hàng sau 15 phút `[Dự kiến — Chưa cam kết chính thức]`.

---

## 8. Xác Thực, Phân Quyền, Lưu Trữ, Tích Hợp Và Xử Lý Lỗi

### 8.1 Xác thực và phân quyền

Hệ thống chỉ có hai vai trò là học viên và quản trị viên `[Confirmed]`. Token truy cập hiệu lực 900 giây, token làm mới xoay vòng và thu hồi theo nguyên tắc một thiết bị cho học viên. OTP 6 chữ số hiệu lực 300 giây, giới hạn 5 lần sai trong 15 phút và mã chỉ được dùng một lần. Các đường dẫn quản trị yêu cầu vai trò quản trị viên, các tài nguyên học tập yêu cầu quyền ghi danh hoặc bài học thử.

### 8.2 Công việc nền

Các công việc gồm tải lên, chuyển mã HLS, phiên âm, lập chỉ mục, lập chỉ mục lại, hết hạn đơn hàng và tổng hợp tiến độ `[Confirmed — Chốt theo hợp đồng 08]`. Mỗi công việc được tạo sau một sự kiện như tải lên xong hoặc chỉnh sửa transcript, có trạng thái đang chờ, đang xử lý, hoàn tất và thất bại, có số lần thử lại và lưu thông điệp lỗi. Máy khách theo dõi qua API trạng thái pipeline thay vì kết nối thời gian thực ở giai đoạn hiện tại: trang quản trị polling mỗi 10 giây, máy khách polling trạng thái thanh toán mỗi 3 giây theo hợp đồng `08`; response lỗi khi hết hạn mức AI gồm mã 429 kèm số lượt còn lại và thời điểm reset (trường `questions_remaining` đã có trong phản hồi 4.1).

### 8.2.1 Vòng đời job và chống chạy trùng (Worker) `[Confirmed — Chốt nội bộ]`

Nhiều worker có thể chạy song song (nhiều tiến trình, nhiều máy). Mỗi bước pipeline là một job trong bảng `pipeline_steps`. Cơ chế nhận việc cụ thể:

1. **Nhận việc có khoá:** trong một transaction, worker chọn các job `status = 'pending'` đã tới hạn (`next_attempt_at IS NULL OR next_attempt_at <= now()`), sắp theo `created_at`, dùng `FOR UPDATE SKIP LOCKED` để **bỏ qua** job mà worker khác đang giữ, rồi cập nhật `status = 'processing'`, `attempt_count = attempt_count + 1`, `started_at = now()`, `lease_expires_at = now() + interval '30 minutes'`.
2. **Lease và heartbeat:** trong lúc chạy, worker cập nhật `progress` và **gia hạn `lease_expires_at` mỗi 30 giây**. Bước phiên âm chạy lâu nhất nên heartbeat là bắt buộc.
3. **Thu hồi job mồ côi:** job còn ở `processing` nhưng `lease_expires_at < now()` nghĩa là worker đã chết. Tiến trình dọn dẹp đưa job về `pending` (nếu còn lượt thử) hoặc `failed`, đồng thời xoá đầu ra dở trước khi chạy lại.
4. **Chu kỳ polling của worker:** 5 giây.
5. **Thử lại:** theo chính sách ở tài liệu `11` mục 11.1 — tối đa 3 lần với backoff 30 giây, 2 phút, 10 phút ghi vào `next_attempt_at`.
6. **Idempotency bắt buộc:** mỗi bước phải chạy lại an toàn. Bước `transcode` xoá thư mục HLS dở trước khi ghi mới; bước ghi transcript, chunk và véc-tơ dùng ràng buộc duy nhất kèm `ON CONFLICT`; không được sinh bản ghi trùng khi job chạy lại.
7. **Trạng thái độc lập từng bước:** bốn bước có thể chạy tuần tự trong cùng một job của video, nhưng trạng thái mỗi bước được lưu riêng để retry đúng một bước mà không chạy lại các bước đã thành công.

### 8.3 Kiến trúc lưu trữ

PostgreSQL lưu toàn bộ dữ liệu quan hệ và véc-tơ trên Amazon RDS `[Confirmed — Chốt nội bộ]`. Object storage chính thức là Amazon S3 cho tệp thô, HLS, ảnh thu nhỏ và ảnh đại diện; Amazon CloudFront chịu trách nhiệm phân phối nội dung `[Confirmed — Chốt nội bộ]`. Không có object storage bền vững cục bộ trên EC2; mọi môi trường dev/test/prod dùng RDS và S3. Transcript, đoạn văn bản và véc-tơ lưu trong PostgreSQL để đảm bảo toàn vẹn và truy xuất trong cùng một giao dịch logic.

Quy ước object key chuẩn được tập trung trong `app/adapters/storage.py` và áp dụng cho mọi môi trường:

| Loại tài nguyên | Prefix/key chuẩn |
|---|---|
| Video thô | `videos/{video_id}/raw/{filename}` |
| HLS playlist và segment | `hls/{video_id}/` |
| HLS master playlist | `hls/{video_id}/master.m3u8` |
| Thumbnail video | `thumbnails/videos/{video_id}/{filename}` |
| Avatar người dùng | `avatars/{user_id}/{filename}` |
| Health check tạm thời | `healthchecks/{uuid}.txt` |

`filename` chỉ được dùng như thành phần cuối của key; Storage Adapter loại bỏ phần thư mục đầu vào và từ chối tên rỗng, `.`/`..` hoặc ký tự điều khiển. URL phân phối ưu tiên `CLOUDFRONT_DOMAIN`, sau đó dùng `S3_PUBLIC_BASE_URL`. Business logic không được tự nối các prefix này.

Mọi thao tác với lưu trữ đối tượng đi qua một interface bộ điều hợp lưu trữ (Storage Adapter) duy nhất với các thao tác chuẩn gồm tải tệp lên, tải thư mục HLS lên, cấp đường dẫn truy cập có chữ ký và xóa tệp. Tầng dịch vụ và worker chỉ gọi interface này, không dùng SDK của nhà cung cấp trực tiếp và không giữ giao dịch cơ sở dữ liệu mở trong lúc chờ phản hồi mạng. Việc thay đổi nhà cung cấp lưu trữ về sau chỉ cần viết bộ điều hợp mới và đổi biến môi trường, không sửa logic nghiệp vụ.

### 8.4 Tích hợp AI và thanh toán

Backend giao tiếp với nhà cung cấp AI qua bộ điều hợp với thời gian chờ 30 giây, mẫu nhắc được quản lý phiên bản và tóm tắt được lưu bộ nhớ đệm theo phiên bản transcript `[Derived / Proposed]`. Giá trị tham số truy xuất (Top-K, ngưỡng, tăng trọng thời gian) và hạn mức hỏi đáp/tóm tắt lấy từ bảng `system_settings` tại mục 5.5 và được tổng hợp lại tại mục 13 của tài liệu `09`; giới hạn dung lượng tải lên lấy từ hợp đồng `08`. Tài liệu này không định nghĩa lại các giá trị đó.

Bộ điều hợp AI được tổ chức thành interface AI Adapter duy nhất gồm ba trình bọc: phiên âm (Whisper), nhúng (Gemini `gemini-embedding-2`, 1536 chiều, phiên bản v1, phân biệt `RETRIEVAL_DOCUMENT`/`RETRIEVAL_QUERY`) và mô hình ngôn ngữ (`gemini-3.5-flash-lite` chính, `gemini-3.5-flash` dự phòng theo chính sách thử mô hình chính 1 lần rồi fallback đúng 1 lần, tổng thời gian không vượt quá 60 giây, kèm xoay vòng/failover đa API key khi đụng giới hạn tần suất). Tầng dịch vụ và worker chỉ gọi interface, không gọi SDK của nhà cung cấp trực tiếp, nên việc thay đổi nhà cung cấp AI về sau không sửa business logic `[Confirmed — Chốt nội bộ]`.

Tích hợp PayOS gồm tạo đơn hàng, trả mã QR, nhận webhook và kích hoạt ghi danh. Endpoint webhook `POST /api/webhooks/payos` xác thực bằng chữ ký HMAC (không dùng JWT) và bắt buộc đảm bảo hai tính chất: **idempotency** — sự kiện trùng lặp cho cùng một mã đơn hàng chỉ cập nhật một lần, gọi lại trả 200 không đổi dữ liệu; và **nguyên tử** — ghi nhận trạng thái `paid` và tạo ghi danh trong cùng một giao dịch database, không tách rời `[Dự kiến — Chưa cam kết chính thức]`. Đơn chỉ được chuyển `paid` khi đang `pending` và chưa quá thời điểm hết hạn.

Báo cáo hành vi học viên ở mức MVP được tổng hợp từ dữ liệu hiện có như ghi danh, tiến độ bài giảng, lần làm bài và nhật ký hỏi đáp AI. Các biểu đồ nâng cao như tỷ lệ bỏ dở theo thời điểm, lượt xem chính xác, retention chi tiết và thời gian học theo phiên yêu cầu telemetry sự kiện riêng; nếu telemetry chưa được bật, Backend chỉ trả các chỉ số tổng hợp hoặc mảng rỗng cho trường nâng cao theo hợp đồng `08` `[Derived / Proposed]`.

### 8.5 Xử lý lỗi và quan sát

Mọi lỗi tuân thủ mã lỗi trong hợp đồng `08` gồm lỗi kiểm tra dữ liệu 400, lỗi xác thực 401, lỗi phân quyền 403 trong đó thiếu ghi danh dùng mã riêng, lỗi không tồn tại 404, lỗi xung đột 409, lỗi nghiệp vụ AI 422 và lỗi hệ thống 500 `[Confirmed]`. Nhật ký JSON ghi định danh yêu cầu, người dùng, bài giảng, video và độ trễ, không ghi thông tin nhạy cảm.

### 8.6 Bảo mật vận hành

Rate limit được áp dụng theo nhóm endpoint nhạy cảm: đăng nhập, gửi OTP, xác minh OTP, hỏi đáp AI, tạo tóm tắt, upload video và webhook thanh toán `[Derived / Proposed]`. Giới hạn được tính theo IP, tài khoản hoặc email tùy luồng; phản hồi khi vượt hạn mức dùng mã 429 theo hợp đồng `08`. CORS chỉ cho phép origin của ứng dụng web quản trị và môi trường phát triển đã cấu hình, không dùng wildcard ở môi trường chính thức.

Webhook PayOS xác thực bằng chữ ký HMAC trên payload gốc, kiểm tra timestamp hoặc mã sự kiện nếu nhà cung cấp gửi kèm để giảm rủi ro phát lại, và xử lý idempotent theo mã đơn hàng. Secret dùng cho JWT, refresh token, PayOS, email, object storage và nhà cung cấp AI chỉ đọc từ biến môi trường hoặc kho bí mật triển khai; secret không được ghi vào log, tài liệu mẫu hoặc mã nguồn. Khi xoay secret, hệ thống ưu tiên cơ chế cho phép song song secret cũ và mới trong một khoảng ngắn với JWT và webhook để tránh làm gián đoạn phiên hợp lệ `[Derived / Proposed]`.

Đường dẫn HLS, tệp thô, ảnh đại diện và ảnh thumbnail được cấp qua signed URL hoặc public URL có phạm vi phù hợp. Signed HLS URL cho bài giảng có phí chỉ được tạo sau khi kiểm tra quyền ghi danh hoặc bài học thử, có thời hạn ngắn và không được lưu lâu dài ở client. Dữ liệu nhạy cảm như mật khẩu gốc, mã OTP gốc, refresh token gốc, chữ ký webhook và nội dung secret không bao giờ lưu dạng plaintext; chỉ lưu hash hoặc metadata cần thiết.

---

## 9. Quyết Định Đã Chốt (Không Còn Xung Đột Mở)

1. DE-01 Giới hạn dung lượng tải lên [Confirmed — Chốt theo hợp đồng 08]: Mỗi yêu cầu tải lên nhiều phần tối đa dưới 200MB. Toàn bộ video hoàn chỉnh tối đa 5GB. Video vượt 200MB được cắt thành nhiều phần và tải lên có thể tiếp tục.
2. DE-02 Tên bước pipeline [Confirmed — Chốt theo hợp đồng 08]: Dùng 4 bước gồm tải lên (upload), chuyển mã (transcode), phiên âm (transcribe) và lập chỉ mục (index) cho API và cơ sở dữ liệu. Hợp đồng 08 hiện ghi tên bước phiên âm là stt, ánh xạ sang phiên âm khi cần tương thích API. Bước chuyển mã tương ứng xử lý HLS, bước phiên âm tương ứng xử lý nhận dạng giọng nói, bước lập chỉ mục tương ứng xử lý lập chỉ mục trong tài liệu 00.
3. DE-03 Tên trạng thái [Confirmed — Chốt theo hợp đồng 08]: Tầng dữ liệu và API dùng hoàn tất cho video và đã thanh toán cho đơn hàng. Tên nghiệp vụ sẵn sàng và thành công chỉ dùng mô tả và hiển thị.
4. DE-04 Cloud stack chính thức [Confirmed — Chốt nội bộ]: Amazon EC2 chạy FastAPI và Worker; Amazon RDS for PostgreSQL + pgvector là cơ sở dữ liệu chính thức; Amazon S3 là object storage chính thức cho tệp thô, HLS, ảnh thu nhỏ và ảnh đại diện; Amazon CloudFront là lớp CDN phân phối nội dung. Không có database hoặc object storage bền vững cục bộ trên EC2. Mọi thao tác object storage đi qua Storage Adapter và mọi truy cập mô hình AI đi qua AI Adapter để business logic không phụ thuộc nhà cung cấp.
5. DE-05 Phạm vi giai đoạn 2 [TBD]: Giám sát nâng cao, đánh giá sao, slide bài giảng và báo cáo phân tích nâng cao thuộc giai đoạn 2.
6. DE-06 Kiến trúc triển khai AWS [Confirmed — Chốt nội bộ]: Phương án chính thức dùng một Amazon EC2 để chạy FastAPI và Worker trong giai đoạn MVP; Amazon RDS for PostgreSQL + pgvector làm database; Amazon S3 làm object storage; Amazon CloudFront làm CDN. Redis/ElastiCache, ECS/Fargate, ALB và các thành phần hạ tầng mở rộng không thuộc stack MVP hiện tại.

---

## 10. Phạm Vi Đối Chiếu Và Ghi Chú Kết Thúc

Phạm vi đối chiếu của tài liệu này gồm lược đồ trong tài liệu `09`, hợp đồng dữ liệu trong tài liệu `08`, các quy tắc nghiệp vụ trong tài liệu `00` và các use case trong tài liệu `02`, cùng các giai đoạn pipeline trí tuệ nhân tạo trong tài liệu `11` sử dụng nền tảng kiến trúc này.
