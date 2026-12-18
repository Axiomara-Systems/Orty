import hashlib
import hmac
from dataclasses import dataclass
import json
import logging
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx
from fastapi import APIRouter, File, Form, Header, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse

from service.api.deps import get_runtime
from service.config import settings
from service.models.schemas import ModelDownloadLinkResponse
from service.models.schemas import ModelPublicUrlTemplateRequest
from service.models.schemas import ModelPublicUrlTemplateResponse
from service.models.schemas import ModelRegistryItemResponse


logger = logging.getLogger("orty.models")

router = APIRouter(prefix="/v1/models", tags=["v1-models"])
admin_router = APIRouter(prefix="/v1/admin/models", tags=["v1-models"])

ALLOWED_HUGGINGFACE_REPOS = {"litert-community/Gemma3-1B-IT"}
ALLOWED_MODEL_SUFFIXES = (".task", ".litertlm", ".tflite", ".gguf")
MAX_MODEL_ID_LENGTH = 512
REGISTRY_FILENAME = "registry.json"
UPLOAD_CHUNK_SIZE = 1024 * 1024
MODEL_SETTING_PUBLIC_URL_TEMPLATE = "public_url_template"


@dataclass(frozen=True)
class PublicDownloadReference:
    download_url: str
    sha256: str | None = None
    size_bytes: int | None = None


def _model_root() -> Path:
    return Path(settings.ORTY_MODEL_STORAGE_ROOT).expanduser()


def _configured_default_model_id() -> str | None:
    candidate = (settings.ORTY_DEFAULT_MODEL_ID or "").strip()
    if candidate and _is_valid_model_id(candidate):
        return candidate
    return None


def _registry_path(root: Path) -> Path:
    return root / REGISTRY_FILENAME


def _has_allowed_model_suffix(model_id: str) -> bool:
    return any(model_id.endswith(suffix) for suffix in ALLOWED_MODEL_SUFFIXES)


def _model_filename(model_id: str) -> str:
    return model_id.rsplit("/", 1)[-1]


def _is_valid_model_id(model_id: str) -> bool:
    candidate = model_id.strip()
    if not candidate or len(candidate) > MAX_MODEL_ID_LENGTH:
        return False
    if "\\" in candidate or "://" in candidate or candidate.startswith("/") or candidate.startswith("."):
        return False
    if not _has_allowed_model_suffix(candidate):
        return False
    parts = candidate.split("/")
    if any(part in {"", ".", ".."} or part.startswith(".") for part in parts):
        return False
    return True


def _huggingface_repo_and_file(model_id: str) -> tuple[str, str] | None:
    parts = model_id.split("/")
    if len(parts) < 3:
        return None
    repo_id = "/".join(parts[:2])
    filename = "/".join(parts[2:])
    if repo_id not in ALLOWED_HUGGINGFACE_REPOS:
        return None
    if not filename or filename.startswith(".") or "/../" in f"/{filename}/":
        return None
    return repo_id, filename


def _validate_model_id(model_id: str) -> str:
    candidate = model_id.strip()
    if not _is_valid_model_id(candidate):
        raise HTTPException(status_code=400, detail="Invalid model_id")
    return candidate


def _default_model_name(model_id: str) -> str:
    base_name = Path(_model_filename(model_id)).stem
    friendly = base_name.replace("-", " ").replace("_", " ").strip()
    return friendly.title() if friendly else model_id


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(UPLOAD_CHUNK_SIZE), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _normalize_sha256(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    candidate = value.strip().strip('"').removeprefix("sha256:").lower()
    if len(candidate) == 64 and all(ch in "0123456789abcdef" for ch in candidate):
        return candidate
    return None


def _coerce_int(value: Any) -> int | None:
    try:
        if value is None:
            return None
        return int(value)
    except (TypeError, ValueError):
        return None


def _load_registry_payload(root: Path) -> dict[str, Any]:
    path = _registry_path(root)
    if not path.is_file():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        logger.warning("model_registry_invalid path=%s", path)
        return {}
    if isinstance(payload, dict):
        return payload
    logger.warning("model_registry_non_object path=%s", path)
    return {}


def _write_registry_payload(root: Path, payload: dict[str, Any]) -> None:
    root.mkdir(parents=True, exist_ok=True)
    path = _registry_path(root)
    tmp_path = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp_path.replace(path)


def _build_entry_from_file(
    path: Path,
    *,
    name: str | None = None,
    sha256: str | None = None,
    size_bytes: int | None = None,
    is_default: bool = False,
) -> dict[str, Any]:
    resolved_name = name.strip() if isinstance(name, str) and name.strip() else _default_model_name(path.name)
    resolved_size = size_bytes if size_bytes is not None else path.stat().st_size
    resolved_sha = sha256.strip() if isinstance(sha256, str) and sha256.strip() else _sha256_file(path)
    return {
        "id": path.name,
        "name": resolved_name,
        "size_bytes": resolved_size,
        "sha256": resolved_sha,
        "is_default": is_default,
    }


def _has_public_download_reference(raw_entry: dict[str, Any]) -> bool:
    for key in ('download_url', 'downloadUrl', 'public_url', 'publicUrl', 'url'):
        candidate = raw_entry.get(key)
        if isinstance(candidate, str) and candidate.strip():
            return True
    return False


def _build_entry_from_registry_entry(
    raw_entry: dict[str, Any],
    *,
    is_default: bool = False,
) -> dict[str, Any]:
    model_id = str(raw_entry.get('id', '')).strip()
    name_value = raw_entry.get('name')
    resolved_name = name_value.strip() if isinstance(name_value, str) and name_value.strip() else _default_model_name(model_id)
    resolved_size = _coerce_int(raw_entry.get('size_bytes')) or 0
    resolved_sha = _normalize_sha256(raw_entry.get('sha256')) or ''
    return {
        'id': model_id,
        'name': resolved_name,
        'size_bytes': resolved_size,
        'sha256': resolved_sha,
        'is_default': is_default,
    }


def _choose_default_model_id(entries: list[dict[str, Any]], registry_default_id: str | None) -> str | None:
    if registry_default_id and any(entry["id"] == registry_default_id for entry in entries):
        return registry_default_id
    explicit_defaults = [entry["id"] for entry in entries if entry.get("is_default")]
    if explicit_defaults:
        return explicit_defaults[0]
    if len(entries) == 1:
        return entries[0]["id"]
    return None


def _sort_model_entries(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(
        entries,
        key=lambda entry: (
            not bool(entry.get("is_default")),
            str(entry.get("name", "")).lower(),
            str(entry.get("id", "")).lower(),
        ),
    )


def _list_model_entries(root: Path) -> list[dict[str, Any]]:
    payload = _load_registry_payload(root)
    registry_default_id = payload.get("default_model_id")
    if isinstance(registry_default_id, str):
        registry_default_id = registry_default_id.strip() or None
        if registry_default_id and not _is_valid_model_id(registry_default_id):
            registry_default_id = None
    else:
        registry_default_id = None
    if registry_default_id is None:
        registry_default_id = _configured_default_model_id()

    entries_by_id: dict[str, dict[str, Any]] = {}
    raw_models = payload.get("models", [])
    if isinstance(raw_models, list):
        for raw_entry in raw_models:
            if not isinstance(raw_entry, dict):
                continue
            raw_model_id = raw_entry.get("id")
            if not isinstance(raw_model_id, str):
                continue
            model_id = raw_model_id.strip()
            if not _is_valid_model_id(model_id):
                continue
            path = root / model_id
            if path.is_file():
                entry = _build_entry_from_file(
                    path,
                    name=raw_entry.get('name') if isinstance(raw_entry.get('name'), str) else None,
                    sha256=raw_entry.get('sha256') if isinstance(raw_entry.get('sha256'), str) else None,
                    size_bytes=_coerce_int(raw_entry.get('size_bytes')),
                    is_default=bool(raw_entry.get('is_default')) or model_id == registry_default_id,
                )
            elif _has_public_download_reference(raw_entry):
                entry = _build_entry_from_registry_entry(
                    raw_entry,
                    is_default=bool(raw_entry.get('is_default')) or model_id == registry_default_id,
                )
            else:
                continue
            entries_by_id[model_id] = entry

    if root.is_dir():
        for suffix in ALLOWED_MODEL_SUFFIXES:
            for path in sorted(root.glob(f"*{suffix}")):
                model_id = path.name
                if model_id in entries_by_id:
                    continue
                entries_by_id[model_id] = _build_entry_from_file(
                    path,
                    is_default=model_id == registry_default_id,
                )

    entries = _sort_model_entries(list(entries_by_id.values()))
    default_model_id = _choose_default_model_id(entries, registry_default_id)
    if default_model_id:
        for entry in entries:
            entry["is_default"] = entry["id"] == default_model_id
    return entries


def _require_admin_secret(x_orty_admin_secret: str | None) -> None:
    configured_secret = (settings.ORTY_ADMIN_SECRET or "").strip()
    if not configured_secret:
        raise HTTPException(status_code=503, detail="Model upload is not configured")
    if x_orty_admin_secret is None or not hmac.compare_digest(x_orty_admin_secret, configured_secret):
        raise HTTPException(status_code=401, detail="Unauthorized")


def _resolve_download_path(root: Path, model_id: str) -> Path:
    resolved_root = root.resolve(strict=False)
    candidate = (root / model_id).resolve(strict=False)
    try:
        candidate.relative_to(resolved_root)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid model_id") from exc
    return candidate


def _is_huggingface_model_id(model_id: str) -> bool:
    return _huggingface_repo_and_file(model_id) is not None


def _get_public_url_template(request: Request) -> str | None:
    runtime = get_runtime(request)
    with runtime.db.connect() as conn:
        row = conn.execute(
            "SELECT setting_value FROM model_settings WHERE setting_key = ?",
            (MODEL_SETTING_PUBLIC_URL_TEMPLATE,),
        ).fetchone()
    if not row:
        return None
    value = str(row["setting_value"] or "").strip()
    return value or None


def _set_public_url_template(request: Request, template: str | None) -> None:
    runtime = get_runtime(request)
    normalized = template.strip() if isinstance(template, str) else ""
    with runtime.db.connect() as conn:
        existing = conn.execute(
            "SELECT 1 FROM model_settings WHERE setting_key = ?",
            (MODEL_SETTING_PUBLIC_URL_TEMPLATE,),
        ).fetchone()
        if normalized:
            if existing:
                conn.execute(
                    "UPDATE model_settings SET setting_value = ?, updated_at = CURRENT_TIMESTAMP WHERE setting_key = ?",
                    (normalized, MODEL_SETTING_PUBLIC_URL_TEMPLATE),
                )
            else:
                conn.execute(
                    "INSERT INTO model_settings (setting_key, setting_value, updated_at) VALUES (?, ?, CURRENT_TIMESTAMP)",
                    (MODEL_SETTING_PUBLIC_URL_TEMPLATE, normalized),
                )
        else:
            conn.execute(
                "DELETE FROM model_settings WHERE setting_key = ?",
                (MODEL_SETTING_PUBLIC_URL_TEMPLATE,),
            )


def _format_public_url_template(template: str, *, model_id: str, root: Path) -> str:
    try:
        candidate = template.format(model_id=model_id, filename=model_id, root=str(root))
    except KeyError as exc:
        raise HTTPException(status_code=500, detail="Invalid public URL template") from exc
    candidate = candidate.strip()
    if not candidate:
        raise HTTPException(status_code=500, detail="Public URL template resolved to an empty URL")
    return candidate




def _huggingface_resolve_url(model_id: str) -> str:
    repo_and_file = _huggingface_repo_and_file(model_id)
    if repo_and_file is None:
        raise HTTPException(status_code=400, detail="Unsupported Hugging Face model_id")
    repo_id, filename = repo_and_file
    revision = quote(settings.ORTY_HUGGINGFACE_REVISION, safe="")
    return f"https://huggingface.co/{quote(repo_id, safe='/')}/resolve/{revision}/{quote(filename, safe='/')}"


async def _resolve_huggingface_download_url(model_id: str) -> PublicDownloadReference:
    token = settings.ORTY_HUGGINGFACE_TOKEN
    if not token:
        raise HTTPException(status_code=503, detail="Hugging Face model broker is not configured")

    resolve_url = _huggingface_resolve_url(model_id)
    headers = {"Authorization": f"Bearer {token}"}
    try:
        async with httpx.AsyncClient(follow_redirects=False, timeout=20.0) as client:
            response = await client.get(resolve_url, headers=headers)
    except httpx.RequestError as exc:
        raise HTTPException(status_code=502, detail="Hugging Face model broker request failed") from exc

    if response.status_code in {301, 302, 303, 307, 308}:
        location = response.headers.get("location", "").strip()
        if location:
            return PublicDownloadReference(
                download_url=location,
                sha256=_normalize_sha256(response.headers.get("x-linked-etag")),
                size_bytes=_coerce_int(response.headers.get("x-linked-size")),
            )
        raise HTTPException(status_code=502, detail="Hugging Face model broker returned a redirect without a URL")
    if response.status_code == 200:
        return PublicDownloadReference(
            download_url=resolve_url,
            sha256=_normalize_sha256(
                response.headers.get("x-linked-etag") or response.headers.get("etag")
            ),
            size_bytes=_coerce_int(response.headers.get("x-linked-size") or response.headers.get("content-length")),
        )
    if response.status_code in {401, 403}:
        raise HTTPException(status_code=502, detail="Hugging Face rejected the configured model broker token")
    if response.status_code == 404:
        raise HTTPException(status_code=404, detail="Hugging Face model artifact not found")
    raise HTTPException(status_code=502, detail=f"Hugging Face model broker failed with status {response.status_code}")


async def _resolve_public_download_url(request: Request, root: Path, model_id: str) -> PublicDownloadReference:
    payload = _load_registry_payload(root)
    raw_models = payload.get("models", [])
    if isinstance(raw_models, list):
        for raw_entry in raw_models:
            if not isinstance(raw_entry, dict):
                continue
            if str(raw_entry.get("id", "")).strip() != model_id:
                continue
            for key in ("download_url", "downloadUrl", "public_url", "publicUrl", "url"):
                candidate = raw_entry.get(key)
                if isinstance(candidate, str) and candidate.strip():
                    return PublicDownloadReference(
                        download_url=candidate.strip(),
                        sha256=_normalize_sha256(raw_entry.get("sha256")),
                        size_bytes=_coerce_int(raw_entry.get("size_bytes")),
                    )
            break

    if _is_huggingface_model_id(model_id):
        return await _resolve_huggingface_download_url(model_id)

    sql_template = _get_public_url_template(request)
    if sql_template:
        return PublicDownloadReference(
            download_url=_format_public_url_template(sql_template, model_id=model_id, root=root)
        )

    template = (settings.ORTY_MODEL_PUBLIC_URL_TEMPLATE or "").strip()
    if template:
        return PublicDownloadReference(
            download_url=_format_public_url_template(template, model_id=model_id, root=root)
        )

    raise HTTPException(status_code=503, detail="Public model download is not configured")

@router.get("", response_model=list[ModelRegistryItemResponse])
async def list_models() -> list[ModelRegistryItemResponse]:
    root = _model_root()
    return [ModelRegistryItemResponse(**entry) for entry in _list_model_entries(root)]


async def _build_model_download_link_response(
    request: Request,
    model_id: str,
) -> ModelDownloadLinkResponse:
    requested_model_id = model_id.strip()
    if not requested_model_id:
        raise HTTPException(status_code=400, detail="Invalid model_id")
    normalized_model_id = _validate_model_id(requested_model_id)
    root = _model_root()
    download_ref = await _resolve_public_download_url(request, root, normalized_model_id)
    return ModelDownloadLinkResponse(
        model_id=normalized_model_id,
        download_url=download_ref.download_url,
        filename=_model_filename(normalized_model_id),
        sha256=download_ref.sha256,
        size_bytes=download_ref.size_bytes,
    )


@router.get('/download-link', response_model=ModelDownloadLinkResponse, response_model_exclude_none=True)
async def get_public_model_download_link(
    request: Request,
    model_id: str = Query(..., min_length=1, max_length=MAX_MODEL_ID_LENGTH),
) -> ModelDownloadLinkResponse:
    return await _build_model_download_link_response(request, model_id)


@admin_router.get('/download-link', response_model=ModelDownloadLinkResponse, response_model_exclude_none=True)
async def get_model_download_link(
    request: Request,
    model_id: str = Query(..., min_length=1, max_length=MAX_MODEL_ID_LENGTH),
) -> ModelDownloadLinkResponse:
    return await _build_model_download_link_response(request, model_id)


@admin_router.get("/public-url-template", response_model=ModelPublicUrlTemplateResponse)
async def get_public_url_template(
    request: Request,
    x_orty_admin_secret: str | None = Header(default=None, alias="x-orty-admin-secret"),
) -> ModelPublicUrlTemplateResponse:
    _require_admin_secret(x_orty_admin_secret)
    return ModelPublicUrlTemplateResponse(public_url_template=_get_public_url_template(request))


@admin_router.put("/public-url-template", response_model=ModelPublicUrlTemplateResponse)
async def set_public_url_template(
    payload: ModelPublicUrlTemplateRequest,
    request: Request,
    x_orty_admin_secret: str | None = Header(default=None, alias="x-orty-admin-secret"),
) -> ModelPublicUrlTemplateResponse:
    _require_admin_secret(x_orty_admin_secret)
    _set_public_url_template(request, payload.public_url_template)
    return ModelPublicUrlTemplateResponse(public_url_template=_get_public_url_template(request))


@router.get("/{model_id}/download")
async def download_model(model_id: str):
    normalized_model_id = _validate_model_id(model_id)
    root = _model_root()
    path = _resolve_download_path(root, normalized_model_id)
    if not path.is_file():
        raise HTTPException(status_code=404, detail="Model not found")
    return FileResponse(path, media_type="application/octet-stream", filename=normalized_model_id)


@admin_router.post("/upload", response_model=ModelRegistryItemResponse)
async def upload_model(
    model_id: str = Query(..., min_length=1, max_length=255),
    file: UploadFile = File(...),
    name: str | None = Form(default=None, max_length=200),
    is_default: bool = Form(default=False),
    x_orty_admin_secret: str | None = Header(default=None, alias="x-orty-admin-secret"),
) -> ModelRegistryItemResponse:
    _require_admin_secret(x_orty_admin_secret)
    normalized_model_id = _validate_model_id(model_id)

    root = _model_root()
    root.mkdir(parents=True, exist_ok=True)
    target_path = _resolve_download_path(root, normalized_model_id)
    target_path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = target_path.with_name(f".{target_path.name}.{uuid.uuid4().hex}.upload.tmp")

    total_bytes = 0
    digest = hashlib.sha256()
    try:
        with temp_path.open("wb") as handle:
            while True:
                chunk = await file.read(UPLOAD_CHUNK_SIZE)
                if not chunk:
                    break
                handle.write(chunk)
                digest.update(chunk)
                total_bytes += len(chunk)
        if total_bytes <= 0:
            raise HTTPException(status_code=400, detail="Uploaded model is empty")
        temp_path.replace(target_path)
    except Exception:
        temp_path.unlink(missing_ok=True)
        raise
    finally:
        await file.close()

    entries = _list_model_entries(root)
    entries_by_id = {entry["id"]: entry for entry in entries}
    existing_entry = entries_by_id.get(normalized_model_id)
    existing_default_id = _choose_default_model_id(entries, _configured_default_model_id())
    resolved_name = (
        name.strip()
        if isinstance(name, str) and name.strip()
        else (existing_entry["name"] if existing_entry else _default_model_name(normalized_model_id))
    )
    entry_is_default = bool(is_default)
    if existing_entry and existing_entry.get("is_default"):
        entry_is_default = True
    if not entries:
        entry_is_default = True
    if existing_default_id == normalized_model_id:
        entry_is_default = True

    entries_by_id[normalized_model_id] = {
        "id": normalized_model_id,
        "name": resolved_name,
        "size_bytes": total_bytes,
        "sha256": digest.hexdigest(),
        "is_default": entry_is_default,
    }
    normalized_entries = _sort_model_entries(list(entries_by_id.values()))
    default_model_id = normalized_model_id if entry_is_default else existing_default_id
    if default_model_id is None and len(normalized_entries) == 1:
        default_model_id = normalized_entries[0]["id"]
    for entry in normalized_entries:
        entry["is_default"] = entry["id"] == default_model_id

    _write_registry_payload(
        root,
        {
            "default_model_id": default_model_id,
            "models": normalized_entries,
        },
    )

    return ModelRegistryItemResponse(**entries_by_id[normalized_model_id])
