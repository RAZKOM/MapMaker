"""Start the MapMaker server:  python run.py"""
import uvicorn

from app.config import HOST, PORT

if __name__ == "__main__":
    print(f"\n  MapMaker is running at http://{'localhost' if HOST in ('127.0.0.1', '0.0.0.0') else HOST}:{PORT}\n")
    uvicorn.run("app.main:app", host=HOST, port=PORT, log_level="warning")
