# Gitea 懒猫微服适配器

为已上架应用 `cloud.lazycat.app.gitea` 跟踪 [Gitea 稳定版本](https://github.com/go-gitea/gitea/releases)。GitHub Actions 每天 10:43（北京时间）检查一次。上游发布新的三段数字版本标签后，工作流拉取相同版本的官方镜像、校验 Gitea 二进制版本，叠加启动适配，在隔离网络测试旧数据升级，再转存镜像到懒猫官方仓库、构建 LPK 并送审。

定制镜像由本仓库 Runner 推送到公开的 `ghcr.io/lazycat-adapter/gitea-adapter`。正式打包前会验证该摘要可匿名读取，并将镜像转存到懒猫官方仓库。

## 管理员首次登录与旧版升级

Gitea 网站管理员账号为 `root`。仅在新安装或升级触发旧密码轮换后，由微服管理员在私有终端读取一次。首次登录并改密成功后，删除 gitea-initial-password 文件。

在已连接目标微服的本机终端查看初始密码：

```sh
lzc-docker exec cloudlazycatappgitea-gitea-1 cat /data/lazycat-admin/gitea-initial-password
```

使用 `root` 登录并按 Gitea 提示设置新密码，成功后执行：

```sh
lzc-docker exec cloudlazycatappgitea-gitea-1 rm /data/lazycat-admin/gitea-initial-password
```

从商店 1.26.2 覆盖升级时，请先停止旧服务并备份完整的 `/lzcapp/var/data`。备份范围包含数据库、配置、Git 仓库、附件和 SSH 密钥。回退到旧程序时要恢复升级前的完整备份。

启动过程中会在开放 HTTP 和 SSH 监听前迁移数据库，并检查旧版创建的本地账号。仍使用旧版内置口令的 root 会收到新的随机初始密码；自行改过的密码会继续生效。现有用户和 LDAP 登录源沿用原数据库。如果旧实例曾向公网开放且使用过默认密码，还应由管理员复核现存会话、访问令牌、SSH 密钥、部署密钥和新增管理员。密码轮换不能撤销第三方已经建立的全部访问方式。

离线测试使用合成账号和仓库，覆盖了旧版默认密码、自行改密的管理员、全新安装和服务重启。

此升级路径支持旧商店包默认使用的 SQLite 数据库 `/data/gitea/gitea.db`。手工迁移到外部数据库的实例需另行验证，启动脚本会在配置不匹配时停止。

### 旧管理员改过用户名但保留了弱口令

若启动日志报告其他本地管理员仍在使用旧口令，服务会在开放端口前停止，并指出账号名。先停用该服务的自动重启，备份数据，再用同一新版镜像的 Gitea CLI 离线改密。在微服上将下面的容器名替换为刚才启动失败的 Gitea 服务容器名：

```sh
OLD='替换为 Gitea 服务容器名'
lzc-docker run --rm -it --network none --volumes-from "$OLD" \
  --entrypoint /bin/bash "$(lzc-docker inspect -f '{{.Image}}' "$OLD")" -ec '
  export USER_UID=$(stat -c %u /data/gitea) USER_GID=$(stat -c %g /data/gitea)
  read -rp "Gitea 账号: " account
  read -rsp "新临时密码: " password
  echo
  exec /usr/bin/entrypoint su-exec git gitea admin user change-password \
    --username "$account" --password "$password" --must-change-password=true'
```

对日志中涉及的账号逐个处理后启动应用。账号下的仓库和权限会继续保留。

## 访问与文件选择

沿用旧应用的子域名、SSH 入口和数据卷。Git HTTPS、Git LFS 和包客户端继续由 Gitea 校验各自的访问权限。管理、网页登录和网盘文件桥需要懒猫登录。已登录微服的用户可在 Gitea 原生登录页选择记住普通本地账号。管理员、LDAP 与双因素认证账号保留 Gitea 自身的验证流程。

打开或保存文件采用懒猫文件选择器，保留本机文件选项。仓库页面的同源源码 ZIP 和 TAR.GZ 可以保存至网盘；超过 32 MiB 或浏览器不支持读取时，回到 Gitea 原生下载。[HTTP 公开路径](https://developer.lazycat.cloud/getting-started/http-route-backend.html#step-configure-public-path) · [文件选择器](https://developer.lazycat.cloud/lazycat-file-picker-auto-intercept.html) · [账号密码注入](https://developer.lazycat.cloud/advanced-inject-passwordless-login.html)

## 手动运行

在 Actions 中打开 **Update Gitea for LazyCat**，点 **Run workflow**。默认仅检查。取消 **dry-run** 后执行真实更新。工作流继承组织 Secret `LZC_API_TOKEN`，对应开发者须有该应用协作者权限。成功送审的版本及审核记录保存在 `.lazycat-action.lock.yml`，对应 LPK 可从仓库 Releases 下载。

## 本地升级验证

在仓库根目录构建候选镜像，下载商店旧包后运行隔离升级测试。测试会创建临时 Docker 网络和卷，并在结束时清理。

```sh
docker build -t gitea-adapter:test image
curl -fL -o /tmp/gitea-1.26.2.lpk https://dl.lazycatmicroserver.com/appstore/lpks/pkgs/cloud.lazycat.app.gitea/cloud.lazycat.app.gitea-v1.26.2.lpk
python3 -B tests/upgrade/check.py /tmp/gitea-1.26.2.lpk gitea-adapter:test
```
