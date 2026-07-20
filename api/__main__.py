"""MEMEX2.0 API 入口：python -m api 启动 uvicorn。"""
import uvicorn


if __name__ == "__main__":
    uvicorn.run("api.app:app", host="127.0.0.1", port=8787, reload=False)
