FROM python:3.10-slim-bookworm

WORKDIR /app

# Install Python dependencies into an isolated venv (avoids /usr/local/bin overlayfs conflicts)
RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy the rest of the application
COPY . .

# Ensure upload storage directory exists
RUN mkdir -p /app/storage/uploads

# Expose Flask-SocketIO port
EXPOSE 5005

CMD ["python", "run.py"]
