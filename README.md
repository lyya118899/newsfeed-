# CADENZZA PREMIUM ENGINE (starter backend)

This backend provides three real processing endpoints for Unity asset files:

1. `POST /api/read-bundle` — accepts `.zip`, `.unity3d`, `.bundle`, or `.assetbundle`; safely extracts ZIP contents and inventories Unity objects with UnityPy.
2. `POST /api/match-shaders?job_id=...` — scans uploaded bundles for Shader and Material objects and reports exact path-ID candidates. It does not guess replacements or create iOS shader variants.
3. `POST /api/convert-textures?job_id=...` — decodes readable Unity `Texture2D` objects to PNG files using UnityPy/Pillow. PNG export is texture processing, not reinsertion into a rebuilt iOS AssetBundle.

## Run locally

```bash
pip install -r requirements.txt
uvicorn main:app --host 0.0.0.0 --port 10000
```

Open `/health` and `/docs` to verify the service.

## Deploy to Render

Create a new Web Service from this folder/repository. Choose Docker runtime. Render uses `Dockerfile` and `render.yaml`.

## Important limitations

- GitHub Pages hosts the browser UI; it cannot run Python. This backend must run as a separate service.
- The shader endpoint only reports evidence-based matches within the uploaded files. Missing CAB dependencies remain unresolved; no guessed shader substitution is made.
- The texture endpoint exports decoded PNGs. It does not encode platform-specific GPU formats, inject assets back into Unity bundles, or produce a valid iOS AssetBundle.
- A genuine iOS AssetBundle rebuild requires a compatible Unity Editor/project and iOS Build Support, which is intentionally outside these three processing modules.
- The browser UI must be configured with the deployed backend URL and CORS origin policy before it can call this API.
