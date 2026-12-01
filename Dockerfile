FROM python:3.10-slim

WORKDIR /app

# Copy requirements first to leverage Docker cache
COPY requirements.txt .

RUN pip install --no-cache-dir -r requirements.txt

# Copy the rest of the application
COPY . .

# Ensure upload storage directory exists
RUN mkdir -p /app/storage/uploads

# Expose Flask-SocketIO port
EXPOSE 5005

CMD ["python", "run.py"]
