"""Run with:  python -m cleanup_agent  [--host 127.0.0.1] [--port 8000]"""
import argparse
import os

import uvicorn


def main() -> None:
    parser = argparse.ArgumentParser(description="Code Cleanup Agent web server")
    parser.add_argument("--host", default="127.0.0.1", help="bind address (default: localhost only)")
    parser.add_argument("--port", type=int, default=int(os.environ.get("PORT", 8000)),
                        help="port (default: $PORT or 8000)")
    args = parser.parse_args()
    uvicorn.run("cleanup_agent.app:app", host=args.host, port=args.port)


if __name__ == "__main__":
    main()
