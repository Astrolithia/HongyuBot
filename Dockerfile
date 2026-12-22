FROM python:3.13-alpine
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app.py drive115.py downloads.py tmdb.py organize.py organizer_ui.py history_ui.py library.py ./
CMD ["python", "-u", "app.py"]
