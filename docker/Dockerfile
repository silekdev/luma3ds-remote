FROM devkitpro/devkitarm:latest

RUN apt-get update && apt-get install -y --no-install-recommends \
        python3-pip \
        python3-setuptools \
        python3-wheel \
    && rm -rf /var/lib/apt/lists/*

# Build native makerom for the container architecture
RUN git clone --depth 1 https://github.com/3DSGuy/Project_CTR.git /tmp/Project_CTR \
    && make -C /tmp/Project_CTR/makerom deps -j"$(nproc)" \
    && make -C /tmp/Project_CTR/makerom -j"$(nproc)" \
    && install -m 0755 /tmp/Project_CTR/makerom/bin/makerom /usr/local/bin/makerom \
    && rm -rf /tmp/Project_CTR

# Install firmtool
RUN git clone --depth 1 https://github.com/TuxSH/firmtool.git /tmp/firmtool \
    && pip3 install --no-cache-dir --break-system-packages /tmp/firmtool \
    && rm -rf /tmp/firmtool

WORKDIR /project
