import uvicorn
from fastapi import FastAPI
app = FastAPI(title = "WEP") 
@app.get("/") 
def home():
    return{"message":"BACKEND"} 
