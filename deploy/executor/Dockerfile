FROM python:3.11.18-slim-trixie@sha256:7032841967d07aa3353905945dc186901c89b6b319c61425f4439f677a4a8a34
RUN sed -i 's|http://deb.debian.org|https://deb.debian.org|g' /etc/apt/sources.list.d/debian.sources && apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends linux-image-cloud-amd64 qemu-system-x86 cpio busybox-static && apt-get clean

# Only the guest gets the job files. There is no host file share or network card.
WORKDIR /executor
COPY guest.py cells.py compute.py preview.py init pack.py ./
COPY wheelhouse/ wheelhouse/
RUN python -E -s -B pack.py
COPY boot.py ./
LABEL org.polyagent.export="1" org.polyagent.resources="1"
USER 65532:65532
ENTRYPOINT ["python", "-I", "-B", "/executor/boot.py"]
