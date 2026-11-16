from fastapi import FastAPI

app = FastAPI(title="SolveStar LLM Gateway")


@app.get("/healthz")
def healthz() -> dict[str, str]:
    return {"status": "ok"}
