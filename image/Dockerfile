ARG SOURCE_IMAGE=docker.gitea.com/gitea:28.4.0@sha256:aa90e8f00b755b0d665214ab9c14447ea44d3190dbe6b6d0cb46cd9c4f55d309
FROM ${SOURCE_IMAGE}

RUN apk add --no-cache python3 py3-argon2-cffi py3-bcrypt \
 && mkdir -p /usr/local/lib/lazycat-gitea \
 && mv /etc/s6/gitea/setup /usr/local/lib/lazycat-gitea/upstream-setup
COPY bootstrap.py identity.py checked-config.ini /usr/local/lib/lazycat-gitea/

# The upstream entrypoint configures USER_UID/USER_GID before running this command.
CMD ["python3", "-I", "/usr/local/lib/lazycat-gitea/bootstrap.py"]
