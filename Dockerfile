FROM python:3.11-slim
RUN useradd -m -u 1000 user
ENV HOME=/home/user PYTHONUNBUFFERED=1 PORT=7860
WORKDIR /home/user/app
COPY --chown=user requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY --chown=user . .
RUN mkdir -p veri && chown -R user:user /home/user/app
USER user
EXPOSE 7860
CMD ["python", "bulut_baslat.py"]
