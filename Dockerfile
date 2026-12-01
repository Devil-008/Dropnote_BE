FROM python:3.10-slim

WORKDIR /app

# Install system dependencies if any are needed for Python packages
# RUN apt-get update && apt-get install -y --no-install-recommends gcc && rm -rf /var/lib/apt/lists/*

# Copy requirements first to leverage Docker cache
COPY requirements.txt .

RUN pip install --no-cache-dir -r requirements.txt

# Copy the rest of the application
COPY . .

# Expose port 3012
EXPOSE 5005

# Command to run the application
# CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "3012"]

CMD ["python", "run.py"]
