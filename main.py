from __future__ import annotations

import json
import os
import shutil
import tempfile
import uuid
import zipfile
from pathlib import Path
from typing import Any

from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse

APP_NAME = "CADENZZA PREMIUM ENGINE"
ROOT = Path(os.getenv("CADENZZA_DATA_DIR", "/tmp/cadenzza_jobs"))
ROOT.mkdir(parents=True, exist_ok=True)
MAX_UPLOAD = int(os.getenv("MAX_UPLOAD_BYTES", str(500 * 1024 * 1024)))

app = FastAPI(title=APP_NAME, version="1.0.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["GET", "POST"],
    allow_headers=["*"],
)


def safe_name(name: str) -> str:
    return Path(name or "upload.bin").name.replace("..", "_")


def job_dir(job_id: str) -> Path:
    if not job_id or any(c not in "0123456789abcdef-" for c in job_id.lower()):
        raise HTTPException(400, "Invalid job_id")
    p = ROOT / job_id
    if not p.is_dir():
        raise HTTPException(404, "Job not found. Upload a bundle first.")
    return p


async def save_upload(upload: UploadFile, destination: Path) -> int:
    total = 0
    with destination.open("wb") as out:
        while True:
            chunk = await upload.read(1024 * 1024)
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_UPLOAD:
                out.close()
                destination.unlink(missing_ok=True)
                raise HTTPException(413, f"Upload exceeds {MAX_UPLOAD // (1024*1024)} MB limit")
            out.write(chunk)
    return total


def safe_extract_zip(zip_path: Path, output: Path) -> int:
    count = 0
    try:
        with zipfile.ZipFile(zip_path) as zf:
            for info in zf.infolist():
                if info.is_dir():
                    continue
                target = (output / info.filename).resolve()
                if output.resolve() not in target.parents and target != output.resolve():
                    raise HTTPException(400, "ZIP contains an unsafe file path")
                target.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info) as src, target.open("wb") as dst:
                    shutil.copyfileobj(src, dst)
                count += 1
    except zipfile.BadZipFile:
        raise HTTPException(400, "The uploaded ZIP file is invalid")
    return count


def unity_files(folder: Path) -> list[Path]:
    return sorted(p for p in folder.rglob("*") if p.is_file() and p.suffix.lower() in {".unity3d", ".bundle", ".assetbundle"})


def load_unity(path: Path):
    try:
        import UnityPy
    except Exception as exc:
        raise RuntimeError("UnityPy is not installed on the server") from exc
    return UnityPy.load(str(path))


def obj_type(obj: Any) -> str:
    return getattr(getattr(obj, "type", None), "name", "Unknown")


def shader_info(shader_obj: Any) -> dict[str, Any]:
    result = {"path_id": int(shader_obj.path_id), "name": "UNKNOWN"}
    try:
        data = shader_obj.read()
        parsed = getattr(data, "m_ParsedForm", None)
        if parsed is not None:
            result["name"] = str(getattr(parsed, "m_Name", "UNKNOWN"))
    except Exception as exc:
        result["read_error"] = str(exc)[:300]
    return result


@app.get("/")
def root():
    return {"engine": APP_NAME, "version": "1.0.0", "status": "online", "modules": ["read-bundle", "match-shaders", "convert-textures"]}


@app.get("/health")
def health():
    return {"ok": True, "engine": APP_NAME, "unitypy_available": _unitypy_available()}


def _unitypy_available() -> bool:
    try:
        import UnityPy  # noqa: F401
        return True
    except Exception:
        return False


@app.post("/api/read-bundle")
async def read_bundle(file: UploadFile = File(...)):
    filename = safe_name(file.filename or "upload.bin")
    jid = str(uuid.uuid4())
    work = ROOT / jid
    source = work / "upload" / filename
    extracted = work / "extracted"
    extracted.mkdir(parents=True, exist_ok=True)
    source.parent.mkdir(parents=True, exist_ok=True)
    size = await save_upload(file, source)

    try:
        if source.suffix.lower() == ".zip":
            zip_entries = safe_extract_zip(source, extracted)
        elif source.suffix.lower() in {".unity3d", ".bundle", ".assetbundle"}:
            shutil.copy2(source, extracted / filename)
            zip_entries = 1
        else:
            raise HTTPException(400, "Upload a .zip or Unity AssetBundle (.unity3d/.bundle)")

        bundles = unity_files(extracted)
        if not bundles:
            raise HTTPException(400, "No Unity AssetBundles were found in the uploaded file")

        reports = []
        for bundle in bundles:
            try:
                env = load_unity(bundle)
                counts: dict[str, int] = {}
                for obj in env.objects:
                    typ = obj_type(obj)
                    counts[typ] = counts.get(typ, 0) + 1
                reports.append({
                    "file": str(bundle.relative_to(extracted)),
                    "status": "readable",
                    "object_count": sum(counts.values()),
                    "object_types": counts,
                })
            except Exception as exc:
                reports.append({"file": str(bundle.relative_to(extracted)), "status": "error", "error": str(exc)[:500]})

        report = {
            "success": any(x["status"] == "readable" for x in reports),
            "module": "READ BUNDLE / UNPACK ANDROID ASSETS",
            "job_id": jid,
            "upload_name": filename,
            "upload_bytes": size,
            "zip_entries_extracted": zip_entries,
            "unity_bundle_count": len(bundles),
            "bundles": reports,
            "note": "This phase extracts ZIP contents and inventories Unity objects. It does not convert the bundle platform.",
        }
        (work / "read_report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
        return report
    except Exception:
        # Preserve job data only after successful read.
        if not (work / "read_report.json").exists():
            shutil.rmtree(work, ignore_errors=True)
        raise


@app.post("/api/match-shaders")
def match_shaders(job_id: str):
    work = job_dir(job_id)
    extracted = work / "extracted"
    bundles = unity_files(extracted)
    if not bundles:
        raise HTTPException(404, "No Unity bundles found for this job")

    shader_index: dict[int, list[dict[str, Any]]] = {}
    materials: list[dict[str, Any]] = []
    variant_collections: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []

    for bundle in bundles:
        try:
            env = load_unity(bundle)
            rel = str(bundle.relative_to(extracted))
            for obj in env.objects:
                typ = obj_type(obj)
                if typ == "Shader":
                    info = shader_info(obj)
                    info["bundle"] = rel
                    shader_index.setdefault(int(obj.path_id), []).append(info)
                elif typ == "Material":
                    try:
                        mat = obj.read()
                        ptr = getattr(mat, "m_Shader", None)
                        path_id = int(getattr(ptr, "path_id", 0)) if ptr else 0
                        file_id = int(getattr(ptr, "file_id", 0)) if ptr else 0
                        matches = shader_index.get(path_id, [])
                        materials.append({
                            "bundle": rel,
                            "material": str(getattr(mat, "m_Name", "")),
                            "shader_path_id": path_id,
                            "shader_file_id": file_id,
                            "same_path_id_shader_objects_seen": len(matches),
                            "candidate_shaders": matches[:5],
                            "status": "candidate_found" if matches else "unresolved_in_uploaded_bundles",
                        })
                    except Exception as exc:
                        errors.append({"bundle": rel, "error": f"Material {obj.path_id}: {str(exc)[:250]}"})
                elif typ == "ShaderVariantCollection":
                    variant_collections.append({"bundle": rel, "path_id": int(obj.path_id), "status": "collection_present_not_rebuilt"})
        except Exception as exc:
            errors.append({"bundle": str(bundle.relative_to(extracted)), "error": str(exc)[:300]})

    # Second pass: resolve references against all Shader objects, including later bundles.
    for item in materials:
        candidates = shader_index.get(item["shader_path_id"], [])
        item["same_path_id_shader_objects_seen"] = len(candidates)
        item["candidate_shaders"] = candidates[:5]
        item["status"] = "candidate_found" if candidates else "unresolved_in_uploaded_bundles"

    unresolved = sum(1 for m in materials if m["status"] != "candidate_found")
    report = {
        "success": True,
        "module": "MATCH SHADERS / IOS SHADERVARIANTS INSPECTION",
        "job_id": job_id,
        "shader_objects_found": sum(len(v) for v in shader_index.values()),
        "material_count": len(materials),
        "unresolved_material_count": unresolved,
        "shader_variant_collections_found": len(variant_collections),
        "materials": materials,
        "shader_variant_collections": variant_collections,
        "errors": errors,
        "note": "This performs evidence-based shader reference matching inside the uploaded files. It does not invent replacement shaders or generate/build iOS shader variants. Missing external CAB dependencies remain unresolved.",
    }
    (work / "shader_report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    return report


@app.post("/api/convert-textures")
def convert_textures(job_id: str):
    work = job_dir(job_id)
    extracted = work / "extracted"
    output = work / "texture_output"
    output.mkdir(exist_ok=True)
    bundles = unity_files(extracted)
    exported: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []

    for bundle in bundles:
        try:
            env = load_unity(bundle)
            for obj in env.objects:
                if obj_type(obj) != "Texture2D":
                    continue
                try:
                    tex = obj.read()
                    image = getattr(tex, "image", None)
                    if image is None:
                        exported.append({"bundle": bundle.name, "path_id": int(obj.path_id), "name": str(getattr(tex, "m_Name", "")), "status": "decode_unavailable"})
                        continue
                    name = safe_name(str(getattr(tex, "m_Name", "texture")) or "texture")
                    out_name = f"{bundle.stem}_{obj.path_id}_{name}.png"
                    out_path = output / out_name
                    image.save(out_path, format="PNG")
                    exported.append({
                        "bundle": str(bundle.relative_to(extracted)),
                        "path_id": int(obj.path_id),
                        "name": str(getattr(tex, "m_Name", "")),
                        "width": int(getattr(tex, "m_Width", image.width)),
                        "height": int(getattr(tex, "m_Height", image.height)),
                        "unity_texture_format": str(getattr(tex, "m_TextureFormat", "unknown")),
                        "output": out_name,
                        "status": "decoded_to_png",
                    })
                except Exception as exc:
                    errors.append({"bundle": bundle.name, "texture_path_id": str(obj.path_id), "error": str(exc)[:300]})
        except Exception as exc:
            errors.append({"bundle": bundle.name, "error": str(exc)[:300]})

    report = {
        "success": len(exported) > 0 and any(x["status"] == "decoded_to_png" for x in exported),
        "module": "CONVERT TEXTURES / PROCESS UNITY TEXTURES",
        "job_id": job_id,
        "texture_objects_processed": len(exported) + len(errors),
        "png_files_created": sum(1 for x in exported if x["status"] == "decoded_to_png"),
        "textures": exported,
        "errors": errors,
        "download_endpoint": f"/api/download-textures/{job_id}",
        "note": "This decodes Unity Texture2D objects to PNG for inspection/processing. PNG export is not the same as converting and reinserting iOS GPU texture formats into a rebuilt Unity AssetBundle.",
    }
    (work / "texture_report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    return report


@app.get("/api/download-textures/{job_id}")
def download_textures(job_id: str):
    work = job_dir(job_id)
    folder = work / "texture_output"
    if not folder.exists() or not any(folder.iterdir()):
        raise HTTPException(404, "No decoded textures available")
    archive = work / "textures_png.zip"
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as zf:
        for p in folder.iterdir():
            if p.is_file():
                zf.write(p, p.name)
    return FileResponse(archive, filename=f"CADENZZA_{job_id[:8]}_textures_png.zip")
