# FaceAttend Platform Architecture Blueprint

This document captures the end-to-end architectural blueprint, system design, data models, and component boundaries for the FaceAttend multi-tenant facial attendance platform.

---

## 1. High-Level Platform Architecture

```text
Android Kiosk / Admin App          Web Console (Next.js 15)
        |                                     |
        | (HTTPS / Bearer token)              | (HTTPS / httpOnly cookies)
        v                                     v
   Backend API Gateway <----------------- Next.js BFF Proxy (/api/proxy/*)
   (FastAPI / Python 3.11)
        |
        +---> PostgreSQL 16 + pgvector (Embeddings, tenant records, audit logs)
        |     (Development fallback: SQLite + in-memory cosine similarity)
        |
        +---> Redis (Challenge nonces, rate limits, revocation cache)
        |
        +---> Face AI Engine (InsightFace / ArcFace embeddings)
```

### Component Status

| Component | Status | Details |
| :--- | :--- | :--- |
| **Backend API** | `Implemented` | FastAPI, SQLAlchemy 2.0, multi-tenant RBAC, vector similarity search. |
| **Web Console** | `Implemented` | Next.js 15 App Router, BFF secure proxy, Tailwind CSS, liquid-glass UI. |
| **Android Kiosk Flavor** | `Partial` | CameraX, ML Kit face detection, interactive liveness, attendance check-in/out. Lock-task mode uses app-pinning with online admin authentication exit; true lockdown requires DPC device-owner provisioning (`adb shell dpm set-device-owner com.facerem.kiosk/com.facerem.core.admin.DeviceAdminReceiver`) to prevent hardware navigation escaping. |
| **Android Admin Flavor** | `Implemented` | Dashboard, employee management, 3-pose face enrollment, reports, settings. |
| **PostgreSQL + pgvector** | `Implemented` | Production database with pgvector cosine distance indexing (`<=>`). |
| **Redis Cache** | `Implemented` | Nonce storage for liveness challenges, token revocation, rate limiting. |
| **Edge IP Camera Daemon** | `Planned` | Standalone edge daemon for RTSP camera stream attendance ingestion. |
| **Docker / docker-compose**| `Implemented` | Production container manifests and compose orchestrations with pgvector & Redis. |

---

## 2. Multi-Tenancy and Authorization

Every tenant-owned record has explicit organization ownership via `organization_id`. Tenant scope is derived exclusively from the authenticated user or device session and validated on every operation. Client-supplied `organization_id` parameters are never trusted.

### Role Hierarchy

- `SUPER_ADMIN`: Cross-tenant platform management (reserved; disabled for general console access).
- `ORGANIZATION_ADMIN`: Full administrative control over an organization's employees, devices, policies, and audit logs.
- `HR_ADMIN`: Employee onboarding, face enrollment, shift assignments, and attendance records management.
- `MANAGER`: Scoped view of subordinate employees and departmental attendance reports.
- `ATTENDANCE_DEVICE`: Machine account for registered Android kiosk devices (scoped exclusively to `/attendance/*` and device heartbeat endpoints).
- `EMPLOYEE`: *Data record only*. Employees check in via facial scans or PINs; they do not have administrative sign-in access.

---

## 3. Data Model Blueprint

The platform uses SQLAlchemy declarative models with PostgreSQL (or SQLite in local dev):

| Table | Status | Purpose |
| :--- | :--- | :--- |
| `organizations` | `Implemented` | Tenant organization profile, slug, and subscription state. |
| `users` | `Implemented` | Administrative user credentials, roles, and 2FA secrets. |
| `employees` | `Implemented` | Employee identity, employee code, department/shift links, PIN hash. |
| `departments` | `Implemented` | Organizational departments. |
| `branches` | `Implemented` | Physical office or work locations. |
| `shifts` | `Implemented` | Work schedule timings, grace periods, and late thresholds. |
| `attendance_devices` | `Implemented` | Kiosk hardware pairings, public keys, and heartbeat status. |
| `device_enrollment_codes` | `Implemented` | 8-character, 15-minute single-use pairing codes for kiosk registration. |
| `cameras` | `Implemented` | Registered camera streams with directionality and assurance levels. |
| `face_profiles` | `Implemented` | 512-dimension ArcFace embeddings, multi-pose references, consent timestamp. |
| `attendance_records` | `Implemented` | Authoritative check-in/check-out logs with confidence score and lateness. |
| `attendance_events` | `Implemented` | Intermediate scan events (PROVISIONAL, CONFIRMED, REJECTED). |
| `audit_logs` | `Implemented` | Immutable trail of administrative actions. |
| `refresh_tokens` | `Implemented` | Hashed refresh tokens with family rotation and revocation tracking. |
| `holidays` | `Planned` | Calendar holidays per organization or branch. |
| `leave_requests` | `Planned` | Employee time-off requests and approvals. |
| `subscriptions` | `Planned` | Stripe/Razorpay billing, tier quotas, and plan enforcement. |

> [!NOTE]
> **Biometric & Audit Photo Storage**:
> Rather than storing binary blobs in the relational database, images are stored on the server filesystem encrypted at rest using AES-authenticated encryption (`security.py`) only when explicitly enabled per tenant (both default to `false`; nothing is stored when `false`):
> - `storage/avatars/<org_id>/<employee_id>.jpg`: Employee enrollment front photo (stored only if `organizations.store_enrollment_avatar=true`; access logged in `audit_logs`).
> - `storage/scans/<org_id>/<employee_id>/<timestamp>_<event_id>.jpg`: Kiosk attendance scan photos (stored only if `organizations.store_scan_snapshots=true`; access logged in `audit_logs`; automatic rolling 7-day retention pruning).

---

## 4. Biometric Pipeline: Enrollment & Recognition

### Face Enrollment Flow (Admin App)

```text
Admin selects employee -> Consent dialog -> Front camera preview
  -> ML Kit Quality & Pose Evaluator (Yaw/Pitch angles)
  -> 3 Pose Captures (Center / Left ~30° / Right ~30°)
  -> Multipart upload to /api/v1/employees/{id}/face/enroll
  -> Backend InsightFace: extract 512-d normalized embeddings
  -> Validate embedding quality & consistency
  -> Store in face_profiles (pgvector) + update employee enrollment status
```

### Attendance Recognition Flow (Kiosk App)

```text
Kiosk CameraX stream -> ML Kit Face Detection -> Stable face lock
  -> Request liveness challenge from backend (or local challenge)
  -> Evaluate liveness gesture (Blink, Turn Left, Turn Right, Smile)
  -> Frame burst capture -> POST /api/v1/attendance/recognize (Device JWT)
  -> Backend InsightFace: extract embedding from best frame
  -> Organization-scoped pgvector cosine similarity search (<=>)
  -> Threshold checks: match score >= 0.45, margin >= 0.08 (ArcFace defaults; 0.62 / 0.05 for stub)
  -> Shift & lateness evaluation -> Record AttendanceRecord
  -> Return match result (Employee name, direction, late status)
  -> Kiosk cooldown timer prevents duplicate double-scans
```

> [!NOTE]
> **Threshold Calibration & Strictness**:
> The operational threshold is calibrated at `0.45` with a margin of `0.08` for ArcFace (`buffalo_l` and `buffalo_s`).
> Setting an uncalibrated threshold of `0.65` falsely rejects $> 59\%$ of genuine users under varying angles and lighting conditions (as empirically verified in `docs/FACE_PIPELINE.md`). At `0.45`, zero false acceptances were observed across 833 impostor pairs on `buffalo_l` (95% confidence upper bound $\approx 0.36\%$ via Rule of Three $\frac{3}{N}$; evaluated on LFW celebrity photography, an optimistic benchmark rather than in-situ kiosk tablet captures), and the margin rule prevents false matches on near-ties.

---

## 5. Client Architecture (Android)

The Android codebase is structured around Clean Architecture with MVVM:

```text
app/
  src/
    main/     # Shared domain, network, models, design system, FaceCaptureSource
    admin/    # Admin flavor: management screens, 3-pose enrollment, reports
    kiosk/    # Kiosk flavor: CameraX scanner, ML Kit detection, PIN fallback
```

### Boundary Rules
- `UI (Compose)` -> `ViewModel` -> `Repository Interface` -> `Network / Local Data Source`.
- Compose screens never import Retrofit or perform business validations.
- `FaceCaptureSource` interface decouples the attendance scan engine from CameraX and ML Kit, allowing mocked unit tests.
- Offline persistence via Room is `Planned`; current builds require an active network connection.

---

## 6. Web Architecture (Next.js Console)

- Built with Next.js 15 (App Router), React 19, and Tailwind CSS.
- **BFF Security Proxy**: All browser network calls go to `/api/proxy/*`.
- JWT access tokens and refresh tokens are stored in `httpOnly`, `SameSite=Lax`, and `Secure` cookies.
- Browser JavaScript never reads or stores authorization tokens.
- Strict CSRF validation: mutating requests (`POST`, `PUT`, `DELETE`, `PATCH`) must include `X-CSRF-Token` matching the `csrf_token` cookie.

---

## 7. API Error Contract

All backend responses use a standard envelope structure:

```json
{
  "success": true,
  "data": {},
  "message": "Operation successful"
}
```

Failure envelope with machine-readable error codes:

```json
{
  "success": false,
  "error": {
    "code": "FACE_NOT_RECOGNIZED",
    "message": "Face could not be recognized."
  }
}
```

### Key Error Codes

`INVALID_CREDENTIALS`, `TOKEN_EXPIRED`, `UNAUTHORIZED`, `FORBIDDEN`, `EMPLOYEE_NOT_FOUND`, `FACE_NOT_FOUND`, `FACE_NOT_RECOGNIZED`, `MULTIPLE_FACES`, `FACE_QUALITY_LOW`, `LIVENESS_FAILED`, `ATTENDANCE_ALREADY_MARKED`, `DEVICE_NOT_AUTHORIZED`, `ORGANIZATION_SUSPENDED`.

---

## 8. MVP Sequence & Roadmap Traceability

The original 22 implementation phases are mapped as follows:
- **Phases 1–14, 16–19**: Core Android foundations, backend RBAC, face AI, attendance kiosk, device pairing, audit logging, reporting, and web console are `Implemented`.
- **Phase 15 (Offline & Poor Network Support)**: Android Room caching and offline scan queueing are `Planned`.
- **Phases 20–22 (Production Hardening & Packaging)**: CI/CD, production Docker deployment, and release signing are `Planned`. Detailed work items are tracked in [docs/ROADMAP.md](ROADMAP.md).

