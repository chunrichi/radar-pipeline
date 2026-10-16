"""Run uvicorn: python -m radar [--host X.X.X.X] [--port N]"""
import argparse
import uvicorn

if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=9090)
    args = ap.parse_args()
    uvicorn.run("radar.api:app", host=args.host, port=args.port, reload=False, log_level="info")
