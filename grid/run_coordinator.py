import os
import uvicorn
if __name__=="__main__":
    port = os.environ.get("COORDINATOR_PORT", "8765")
    if not (port.isascii() and port.isdigit() and 1 <= int(port) <= 65535):
        raise SystemExit("COORDINATOR_PORT must be an integer 1..65535")
    uvicorn.run("grid.coordinator:app",host="0.0.0.0",port=int(port))
