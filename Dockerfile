FROM python:3.11-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY ga6_agent.py .
ENV PYTHONUNBUFFERED=1
EXPOSE 8000
CMD ["python", "-u", "ga6_agent.py"]
