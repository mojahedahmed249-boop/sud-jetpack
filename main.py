import uvicorn
from fastapi import FastAPI
app = FastAPI(title = "WEP") 
@app.get("/") 
def home():
    return{"message":"BACKEND"} 
uvicorn.run(app, host="0.0.0.0", port=8000)