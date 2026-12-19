# 三库管理与预发公开快照

适用于已经执行过首次 `open` 的站点。在与活动槽一致的发布包根目录，以网站服务用户运行。下面是 Bash 示例，按实际挂载修改 `STATE` 和环境名。站点维护和恢复按[第一阶段手册](phase1-maintenance.md)执行。

## 查询与修正

管理工具从 `--state-dir`（或 `STATE_DIRECTORY`）和 `--environment` 找到当前工作集。环境可为 `local`、`staging`、`production`。模型审计的 `--all-desks` 只查询公开桌。管理工具可显式指定某张预留桌，不会把它改为公开。

~~~bash
STATE=/var/lib/goldbach-web
SITE=(--state-dir "$STATE" --environment production)
DESK=goldbach
python3 -B deploy/credit_points.py "${SITE[@]}" --desk "$DESK" --list
python3 -B deploy/record_additional_proof.py "${SITE[@]}" --desk "$DESK" --list
python3 -B deploy/ban_actor.py "${SITE[@]}" --list
python3 -B ops/afdian.py status "${SITE[@]}"
python3 -B tools/sync_models.py audit "${SITE[@]}" --all-desks --json
~~~

写入前先 `hold`，确认站点维护、外部写端已停，制作并验证当前整组恢复点。每条写命令都会创建独立工作集，预留完整副本空间，保留原工作集。校验通过后才切换绑定，命令结束时站点仍处于维护。遇到报错或中断先核对当前绑定、业务记录与恢复点，禁止凭退出码盲目重试。按需逐条执行下方示例，变量均需替换为已核实的审计材料。

~~~bash
python3 -B deploy/credit_points.py "${SITE[@]}" --desk "$DESK" \
  --credit --run-id "$RUN_ID" --points "$POINTS" --reason "$REASON"
python3 -B deploy/record_additional_proof.py "${SITE[@]}" --desk "$DESK" \
  --record --run-id "$RUN_ID" --source-sha256 "$SOURCE_SHA256" \
  --commit-sha "$PROOF_COMMIT" --file-path "$ARCHIVE_PATH" --reason "$REASON"
python3 -B deploy/ban_actor.py "${SITE[@]}" --ban --uid "$GITHUB_UID" --reason "$REASON"
~~~

- 补分和追加证明按桌匹配原记录、分配编号。撤销用同一工具和同一桌的 `--revoke --id "$ROW_ID"`，不同桌可有相同编号。记录操作前后清单和依据。手工补分未提供 run ID 时不具备按运行号去重的能力。
- 封禁跨桌生效，和回收未提交、未接收、未完成且未释放的租约在核心库同一事务中完成。解除使用 `--unban --uid "$GITHUB_UID"`，不会重建已释放的租约。
- 爱发电手工核对写入使用 `ops/afdian.py sync` 加同一组站点参数，需维护窗口和相应平台的访问配置。预发标志镜像仅支持 `ops/snapshots/sync_public_logos.py --state-dir "$STAGING_STATE" --environment staging`。这两项会访问外部服务，本地离线演练只使用模拟响应。不要同时运行旧定时器和站内同步。
- 修改后重新查询并核对审计材料。确认所有操作完成且其他写端已停，再按手册执行 `ops/phase1_site.py open --confirm-writers-stopped`。此时无需再传旧快照或初次合库成品。
- 未绑定的旧站可沿用旧版参数。绑定后即使在维护期间，也禁止用旧文件名、`--db` 直连三库、符号链接或硬链接绕过工作集。不要将这些工具用于迁移原件或备份。

## 预发公开快照

沿用 `ops/snapshots/snapshot.py` 的发布任务。将 `PRODUCTION_STATE` 指向实际状态目录，将 `PRODUCTION_APP` 指向同一发布包的 `deploy`，保留其同级 `ops` 目录。未绑定旧版站点才使用 `PRODUCTION_CATALOGUE`。导出进程需要私有临时空间容纳两个业务库、图谱和 SQLite 临时文件，按需将 `TMPDIR` 指向访问受限的本地临时盘，禁止放在公开快照目录。

导出可在读写期间执行。它从绑定工作集用 SQLite 只读事务和 backup 接口读取已提交的 WAL，使用批准题库及临时副本生成公开数据。只发布公开桌的概览、排行榜、紧凑任务清单及限定字段的历史判定。明确预留的任务及所属桌会被排除，已退出题库的历史公开判定仍保留。导出期间更换绑定、文件身份不符、缺失有效绑定或主桌关键数据为空时，任务失败并保留上一份公开快照。

公开快照使用两个数据库各自的只读快照，不能代替停写后的整组恢复点。原始工作库、临时副本、账号、凭据、回调和证明附件均不得同步到预发或公开目录。

本地离线回归用 `python3 -B -m unittest discover -s tests -t . -p 'test_three_db_admin.py'`，只生成一次性合成数据。
