# 📋 项目进度追踪

> **项目名称：** B站探店视频深度解析与 Agent MCP 服务
> **最后更新：** 2026-12-06
> **当前阶段：** Phase 3.0 — 实体归一化、高德短名老字号精修与 `pgvector` 单容器向量检索升级（已完成）→ 真实 Agent (Claude Desktop / Cursor) 消费与第③层餐后反馈闭环
> **整体进度：** 在 Phase 2 基础上完成同店菜品变体归并、餐厅前缀别名双向匹配、高德短名老字号与品类后缀防误配精修、存量 19→17 店 / 207→180 菜 / 260→248 评价清洗（共享菜由 47 提升至 59 道），并落地 `pgvector` 单容器默认向量后端与全量 248 条评价语义检索验证；全套自动化测试扩展至 **134/134 通过**。

---

## 🏗️ 已完成的工作

### 2026-12-06 — Phase 3.0：实体归一化、高德短名老字号精修与 `pgvector` 单容器向量检索升级

**完成内容：** 攻克实采联调沉淀的菜品近义/异体字变体分散、餐厅前缀单向匹配与高德短名老字号/品类后缀误配三项实体质量长尾问题，完成存量数据库事务性清洗（清理 2 家历史遗留错标样本、合并 14 组菜品变体、修正 2 家北京老字号 POI），并将向量检索默认后端升级为 `pgvector` 单容器架构（保留 `VECTOR_BACKEND=milvus` 切换兼容），跑通 248 条评价全量向量化、语义检索与单容器 MCP Server 联调。全套非集成测试扩展至 **134/134 通过**，收尾执行 `docker compose stop` 确认 0 容器运行。
- [x] **实体归一化与同店变体归并 (`src/evidence/normalize.py`, `src/storage/pg_store.py`, `src/pipeline/runner.py`)**：
  - 新增 `canonical_dish_key`（简繁/异体字 `熘→溜` `粘→沾` `鳜→桂`、规格括号与纯营销前缀剥离，保留 `冻切`/`红烧`/`清炖`/`羊油` 等核心切法烹法词）、`dishes_conflict`（主料/烹法/切法互斥护栏）与 `match_dish_in_restaurant`（Tier 1 规范键 + Tier 2 跨视频高相似度归并 + 同视频互斥锁）；
  - 新增 `strip_restaurant_prefixes`、`restaurant_core_name` 与 `is_valid_restaurant_alias`，`PostgresStore.find_restaurant_by_name` 升级为同城双向子串+核心名召回，解决 `满恒记` ↔ `牛街清真满恒记` 反向匹配并拦截泛化词与冲突分店；
  - `PipelineRunner._store_extraction` 接入入库前同店变体对齐与同视频别名去重；`PostgresStore` 新增事务性 `merge_dishes`、`merge_restaurants`、`delete_restaurant` 与 `fix_malformed_geo_fields`。
- [x] **高德短名老字号 POI 排序与泛化品类后缀防误配 (`src/geocode/amap_client.py`)**：
  - 统一先 `strip_branch_name` 与简繁归一后再比较品牌主名，区分已知地域/清真前缀与陌生前缀同后缀（如 `祥顺砂锅居` 施加重罚），避免短名老字号被同后缀它店顶替；
  - 新增通用餐饮品类尾缀剥离校验（拦截仅共享 `羊肉泡馍` 等品类尾缀但核心品牌零重合的误匹配）、`_candidate_rank_score`（细分类别/总店/原生排位决胜分）、`_as_str` 过滤空数组 `[]` 防 `{}` 写入，以及 `search_poi_candidates` 单次 QPS 限流退避重试。
- [x] **存量实库清洗与可信度重算 (`scripts/cleanup_entities.py`, `scripts/trust_report.py`)**：
  - 先导出清洗前备份至 `E:\FoodMCP_Backup\food_recommendation_pre_phase3.sql`，随后 `--apply` 清理 2 家早期遗留错标历史样本、合并 14 组同店菜品变体（`糟溜鱼片`/`糟熘鱼片`、`三不沾`/`三不粘`、`砂锅白肉`/`精品砂锅白肉（小份）`、`金牌麻酱糖饼` 4 变体、`羊油/酱油麻豆腐`、`交流/交肉丸子` 等；`冻切苏尼特肥瘦` 与 `苏尼特肥瘦` 等互斥菜未误并），并重核验修正 `东兴楼`（东直门店）与 `砂锅居`（西四店），保留 `同和居`/`北平楼`/`河沿肉饼` 等已核验原分店；
  - 清洗后全库共 **5 UP 主、17 家餐厅、180 道菜品、248 条评价**，共同评价共享菜由 **47 道提升至 59 道**，原话可核对率 **96.8%（240/248）**；`trust_report --update-db` 更新 5 位 UP 主综合可信度；清洗后快照备份至 `E:\FoodMCP_Backup\food_recommendation_pre_pgvector.sql`。
- [x] **`pgvector` 单容器后端、增量同步与 MCP 联调 (`docker-compose.yml`, `config/settings.py`, `src/storage/pgvector_store.py`, `src/storage/vector_store.py`, `src/mcp_server/server.py`, `scripts/sync_vectors.py`)**：
  - `docker-compose.yml` 的 `postgres` 服务升级为 `pgvector/pgvector:pg15`（沿用 `pg_data` 卷与 `mem_limit: 512m`，`REINDEX DATABASE` 后启用 `vector 0.8.7`）；
  - 新增 `VectorSettings`（`VECTOR_BACKEND=pgvector|milvus`）、零新增依赖的 `PgVectorStore`（自动建 `review_embeddings` 表与 `HNSW vector_cosine_ops` 索引）及 `create_vector_store()` 工厂；
  - 新增 `scripts/sync_vectors.py` 并将全部 **248 条**评价经 `text-embedding-3-small` 向量化写入 `review_embeddings`，二次运行验证 0 待同步幂等跳过，3 组自然语言正向/避雷检索实测精准命中；
  - 修复 `src/mcp_server/server.py`：`startup()` 拆分为三库独立容错初始化（单容器模式下 Neo4j 离线不再阻断 `PgVectorStore` 初始化），`run()` 在 Windows 下切换 `WindowsSelectorEventLoopPolicy` 修复 `psycopg3` 异步连接报错，并跑通单容器 `_search_dish` 与 `_get_restaurant_review` 实测。
- [x] **测试与质量验证 (`tests/test_entity_normalize.py`, `tests/test_pgvector_store.py`, `tests/test_amap.py`)**：全套 `pytest tests/ -m "not integration" -q` 达 **134 passed**，`scripts.run_eval --mock` 全指标 100.0%。

### 2026-12-06 — `--pg-only` 模式、真实三库探针通过与 5 UP 主北京实测闭环

**完成内容：** 落地 `--pg-only` 与精准筛选参数（`--bvid`/`--keyword`/`--max-pages`），拉齐全部 5 个 Docker 镜像并跑通真实三库探针（`test_real_three_stores_roundtrip`），随后以 5 位在北京探店存在真实交集的 B 站 UP 主共 37 支视频（19 家餐厅、207 道菜品、260 条评价）完成小规模实采联调，定位并修复 4 项真实数据缺陷，并完成工作流底座升级（ASR 云端接口与 `auto` 设备降级、B 站扫码刷新 Cookie、按餐厅批量 Embedding）。全套单元测试扩展至 **118/118 通过**（含真实三库集成探针单独验证通过），收尾已执行 `docker compose stop` 释放全部容器内存。
- [x] **工作流与模型底座升级 (`config/settings.py`, `src/transcriber/whisper_transcriber.py`, `scripts/refresh_bilibili_cookie.py`, `src/pipeline/runner.py`)**：
  - **ASR 兜底升级**：`WhisperSettings` 新增 `WHISPER_PROVIDER`（支持 `local` / OpenAI 兼容云端 `api`）、`WHISPER_DEVICE=auto`（无 CUDA 时自动降级 `cpu` 防止崩溃）与 `WHISPER_DOWNLOAD_ROOT`（支持权重缓存迁至非系统盘如 `E:\ModelCache\whisper`）；
  - **B 站凭据预检与官方扫码刷新**：`BilibiliClient.check_credential()` 在 `run_pipeline` 启动前预检登录态失效告警；新增 `scripts/refresh_bilibili_cookie.py` 基于 `bilibili_api.login_v2.QrCodeLogin` 终端扫码自动原位刷新 `.env`；
  - **按餐厅批量 Embedding**：`PipelineRunner._store_extraction` 由逐道菜串行请求改为按餐厅批量调用 `get_embeddings_batch` 后单次 `vector.insert`。
- [x] **轻量 `--pg-only` 模式与精准筛选 CLI (`src/pipeline/runner.py`, `scripts/run_pipeline.py`)**：
  - `PipelineRunner` 与 `run_pipeline.py` 新增 `--pg-only`（仅初始化/写入 PostgreSQL，跳过 Neo4j、Milvus 与 Embedding 调用，显著降低本地调试内存与 API 成本）；
  - 新增 `--bvid`（按指定 BV 号批量拉取元数据采集）、`--keyword`（在 `limit` 截断前按标题/简介二次过滤）与 `--max-pages` 参数，并保持与既有 CLI 调用完全向后兼容；
  - `tests/test_pipeline_state.py` 新增 3 项单元用例覆盖 `--pg-only` 隔离、关键词过滤与 `--bvid` 直采。
- [x] **Docker 真实三库拉齐与探针验证 (`docker-compose.yml`, `tests/test_integration_e2e.py`)**：
  - 完成 `neo4j:5-community`、`quay.io/coreos/etcd:v3.5.5`、`milvusdb/minio:RELEASE.2024-12-18T13-15-44Z` 与 `milvusdb/milvus:v2.4.0` 拉取；
  - 五容器联合启动进入健康状态后，真实运行 `FOODMCP_RUN_INTEGRATION=1 pytest tests/test_integration_e2e.py -m integration -v`，`test_real_three_stores_roundtrip` 一次通过（PG 建表查询 + Neo4j 约束 + Milvus HNSW 集合加载）。
- [x] **5 UP 主北京交叉探店实采联调（37 支视频 / 19 家餐厅 / 207 道菜品 / 260 条评价）**：
  - 覆盖 10 家多 UP 主共同探访的北京餐厅（含 4 UP 交叉 2 家、3 UP 交叉 4 家、2 UP 交叉 4 家）及跨城校验样本；
  - **多 UP 主共识/争议与同行一致率**：产出真实共同评价菜品 47 道（100 条去重共同评价记录），`四季民福` 烤鸭（2/2 推荐共识）、`同和居` 三不沾（2/2 推荐共识）、`东兴楼` 酱爆鸡丁（3/3 推荐共识）与九转大肠（2/2 踩雷共识）、`海碗居` 炸酱面（3 一般 1 踩雷争议）与干炸丸子（2 踩雷 1 推荐争议）、`砂锅居` 砂锅白肉（1 推荐 2 一般争议）等均正常分化；`trust_report --update-db` 成功更新 5 位 UP 主综合可信度（同行校准范围 `0.375 ~ 1.000`，样本仅 3 道的 UP 主按 `<5` 阈值保持 `未计算`）；
  - **商单与中插带货核查**：实采集中包含的 5 支中插带货广告视频（按摩仪/家纺/服饰/电商链接等）全部未被误杀（`is_sponsored=False`）。
- [x] **真实数据暴露的 4 项缺陷与定向修复**：
  - **1）商单识别防口语自嘲误杀 (`src/evidence/sponsorship.py`)**：实测发现 UP 主称赞菜品时的自嘲句式（如“今天已经变成一期恰饭视频了，因为我觉得每个都好吃”）会触发 `"恰饭视频"` 误判（一度导致同店评价被整期标为仅商单、排除出共识）。新增 `_RHETORICAL_MARKERS` 口语自嘲/比喻前缀窗口（仅作用于转录文本，标题/简介与真实声明不受影响），重跑后恢复真实共识与 0 误杀；
  - **2）原话归属闸门容错优化 (`src/evidence/quotes.py`)**：实测发现字幕同音错字或同店菜品共享 2 字后缀（如两道均含“肥肠”的菜）会误触发串菜拦截。新增“原话本身明确点名该菜且未被包含性同行菜抢占”直通判定，并在同行锚点回退中排除当前菜名共享短后缀；`backfill_evidence` + 复核后，全库 260 条评价原话可核对率由 **91.5%（238/260）提升至 96.9%（252/260）**；
  - **3）跨省地域防 `--city` 兜底覆盖 (`src/geocode/amap_client.py`, `src/pipeline/runner.py`)**：补充常见探店城市至 `KNOWN_CITIES`，新增 `KNOWN_REGIONS` 与 `infer_region`（标题仅识别前置或分隔符后显式地域，避免把“新疆大盘鸡”菜系词误判为地域），解决跨省无城市名标题在 `--city 北京` 兜底下被错标为北京并触发北京高德检索的问题；
  - **4）分店名称与高置信度地理核验防降级保护 (`src/storage/pg_store.py`, `src/pipeline/runner.py`)**：修复模糊匹配已有无分店名餐厅时 `upsert_restaurant` 用新入库分店后缀覆写全库餐厅名、以及后续低置信度高德匹配（`geo_verified=False`）覆写已有 `geo_verified=True` 的缺陷。
- **实测沉淀的后续优化点（供 Phase 3 推进）**：
  - **同店菜品近义/异体字归一化**：实测中同一餐厅出现少量 1–2 字差异菜名未能自动合并（如 `糟溜鱼片` vs `糟熘鱼片`、`羊肉饼` vs `羊肉肉饼`、`干炸丸子` vs `干炸小丸子`、`麻豆腐` vs `羊油/酱油麻豆腐`），后续可在入库或聚合层引入同店菜名归一化映射；
  - **餐厅前缀变体与高德老字号 POI 排序**：如品牌带前缀别名（`牛街清真满恒记` vs `满恒记`）反向子串检索召回，以及部分短名老字号在高德接口中需结合商圈/知名老店权重防偏匹配；
  - **餐后真实反馈积累**：目前北极星指标仍缺少真实食客通过 `report_dining_outcome` 回写的餐后反馈数据。

### 2026-12-05 — Docker 资源与自启治理 + 真实 PostgreSQL 15 联调验证

**完成内容：** 针对数据库容器开机自启占内存及上游 `minio/minio` 镜像下架问题，完成 `docker-compose.yml` 治理并在真实 PostgreSQL 15 容器上跑通全部 Phase 2 迁移与脚本，验证后已 `docker compose stop` 释放全部容器内存。
- [x] **Docker 资源与防自启治理 (`docker-compose.yml`)**：
  - 全部 5 个服务统一设为 `restart: "no"`，并配置内存上限（`postgres: 512m`、`neo4j: 1g` 含堆/页缓存约束、`etcd: 512m`、`minio: 512m`、`milvus-standalone: 1536m`），密码改从 `.env` 注入；
  - 将已从 Docker Hub 下架的 `minio/minio:RELEASE.2023-03-20T20-16-18Z` 替换为 Milvus 官方维护镜像 `milvusdb/minio:RELEASE.2024-12-18T13-15-44Z`（健康检查 `mc ready local`）；
  - 对本机已有 `food_postgres` 执行 `docker update --restart=no`，联调后通过 `docker compose stop` 清零运行中容器并保留 `pg_data` 数据卷。
- [x] **真实 PostgreSQL 15 增量迁移与脚本实测**：
  - `init_tables()` 成功对已有库完成增量迁移（`is_sponsored`、`sponsorship_signal`、`dining_outcomes` 等），`get_verification_stats()`、`get_shared_dish_reviews()`、`list_up_master_review_counts()`、`find_restaurant_by_name` 跨城隔离查询均正常执行；
  - `python -m scripts.backfill_evidence` 回填已有 11 条评价，原话可核对 `11/11`（**100.0%**）；
  - `python -m scripts.trust_report --update-db` 正常运行并更新 1 位 UP 主的 `credibility_score`。
- **尚未完成的联调项**：本次在拉取 `neo4j:5-community` 与 `milvusdb/milvus` 时因当前网络访问 Docker Hub 出现 TLS 握手超时，三库真实连通探针（`test_real_three_stores_roundtrip`）待网络拉通相应镜像后再行执行。

### 2026-12-05 — Phase 2.3：反馈防护与个人口味对齐、Whisper 兜底、端到端集成测试与 CI

**完成内容：** 补齐远程化前的写入防护与个人口味匹配、补全 CC > AI > Whisper 无字幕兜底闭环、建设有状态端到端集成测试与真实三库探针，并配置 GitHub Actions CI。全套自动化测试 **108/108 通过**（1 个需 Docker 环境的真实三库集成探针在未设置 `FOODMCP_RUN_INTEGRATION=1` 时自动跳过）。
- [x] **餐后反馈安全防护与个人口味对齐 (`src/evidence/feedback.py`, `src/storage/pg_store.py`, `src/mcp_server/server.py`)**：
  - `report_dining_outcome` 支持可选 `MCP_FEEDBACK_TOKEN` 鉴权、`MCP_FEEDBACK_REQUIRE_REPORTER_ID` 强制匿名标识、`MCP_FEEDBACK_MAX_PER_HOUR` 滑动窗口限流（`FeedbackRateLimiter`）以及 `note` 500 字符截断；
  - `summarize_personal_alignment` 按指定 `reporter_id` 拆分该食客与 UP 主在各菜系上的口味一致率；`get_up_taste_profile` 支持传入可选 `reporter_id` 返回 `personal_alignment`（保持 MCP 工具总数为 6 个）。
- [x] **Whisper 无字幕兜底链路 (`src/collector/audio_downloader.py`, `src/pipeline/runner.py`, `scripts/run_pipeline.py`)**：
  - 新增 `BilibiliAudioDownloader`，从 B 站提取最低带宽纯音频流缓存至 `data/videos/{bvid}.m4a`；
  - `PipelineRunner.run` 与 `run_pipeline.py` 新增 `--whisper-fallback` 开关，无字幕视频在开启后自动下载音频并调用 `WhisperTranscriber` 转写。
- [x] **端到端集成测试与 CI (`.github/workflows/ci.yml`, `tests/test_integration_e2e.py`)**：
  - 新增有状态内存三库全链路 E2E 测试，覆盖幂等重跑、商单剔除、跨城/分店消歧、MCP 工具联动、`personal_alignment` 与 `trust_report`；
  - 新增 `@pytest.mark.integration` 真实三库连通性与建表探针；配置 GitHub Actions CI 在每次推送 `main` 与 PR 时自动运行 `-m "not integration"` 测试集及 `scripts.run_eval --mock`。
- [x] 同步更新 `.env.example`、`PORTFOLIO.md`、`README.md`、`SUMMARY.md` 与 `PROGRESS.md`；全套测试 **108 passed, 1 skipped**。

### 2026-12-05 — Phase 2.2：线上归属闸门、第②层可信度合成与 7 支真实字幕评测

**完成内容：** 把菜品-原话归属核验接入线上入库闸门，落地第②层综合可信度计算与持久化，为评测引擎补充 ASR 别名容错并在 7 支真实 AI 字幕上跑出基准报告；同步更新 `README.md` 与 `SUMMARY.md`。全套单元测试扩充至 **103/103 全部通过**。
- [x] **线上原话归属闸门 (`src/evidence/quotes.py`, `src/pipeline/runner.py`)**：
  - 抽取 `_assess_dish_attribution` 供离线评测与 `locate_quote` 共用；`PipelineRunner._store_extraction` 传入当前餐厅全部菜名，明确串菜/对调的原话强制标为 `quote_verified=False` 且不记录时间点。
- [x] **第②层可信度合成与写回 (`src/evidence/credibility.py`, `src/storage/pg_store.py`, `src/mcp_server/server.py`, `scripts/trust_report.py`)**：
  - 新增 `compute_up_credibility`：按食客一致率（0.7）+ 留一法同行一致率（0.3）合成总分与分菜系矩阵；商单率 `sponsored_rate` 独立披露不混入分数；样本不足时保持 `None`（MCP 仍返回"未计算（...）"）。
  - `PostgresStore` 新增 `update_up_credibility` 与 `list_up_master_review_counts`；`trust_report.py` 支持 `--update-db` 写回数据库。
- [x] **Eval 别名支持与 7 支真实字幕评测 (`src/eval/evaluator.py`)**：
  - `ExtractionEvaluator` 支持金标准 `aliases`，避免 LLM 主动纠偏 ASR 谐音菜名时被字面匹配误扣分；
  - 在本地 `data/eval/real_hard_cases.json` 扩充至 7 支真实 B 站 AI 字幕（含 3 条中插带货广告干扰），`deepseek-chat` 实测结果：Schema 合规率 **100.0%**、餐厅 F1 **100.00%**、菜品 F1 **97.14%**、情感准确率 **97.06%**、Macro-F1 **90.77%**、**踩雷误报推荐率 0.00%**（混淆矩阵：推荐 25/25、一般 6/6、踩雷 2/3）、原话保真率 **100.00%**、菜品归属率 **100.00%**（带货广告 0 条混入）。
- [x] **多 UP 主批量采集 CLI (`scripts/run_pipeline.py`)**：支持多次传入 `--up-mid` 批量运行与状态查询。
- [x] `tests/test_phase2_trust.py` 新增 7 个测试，全套 **103/103 通过**。

### 2026-12-05 — Phase 2.1：同城分店消歧、菜品-原话归属核验与真实字幕评测

**完成内容：** 攻克同城分店误合并与“原话对调无法检出”两项遗留缺陷，并在本地基于 4 份真实 B 站 AI 字幕运行 `deepseek-chat` 真实评测，全套单元测试扩充至 **96/96 全部通过**。
- [x] **同城同名分店消歧 (`src/geocode/amap_client.py`, `src/storage/pg_store.py`)**：
  - 新增 `extract_branch_name`、`strip_branch_name` 与 `branches_conflict`，统一括号/全角/空格/连字符分店后缀及“分店→店”写法；
  - `PostgresStore.find_restaurant_by_name` 在模糊匹配阶段按品牌主名召回最多 10 条候选，严格过滤明确冲突的不同分店（如故宫店与王府井店不再合并），同时允许全角/半角同分店合并。
- [x] **菜品-原话归属核验 (`src/evidence/quotes.py`, `src/eval/evaluator.py`, `scripts/run_eval.py`)**：
  - 新增 `check_dish_attribution`：在原话通过字幕核验后，进一步校验上下文窗口内该原话是否确实归属当前菜品、未被同店其他菜品抢占，精准捕获两道菜原话对调（张冠李戴），对 ASR 严重错字无法定位菜名时返回 `None` 避免误杀；
  - `ExtractionEvaluator` 与 `EvalReport` 新增 `dish_attribution_rate`（菜品-原话归属准确率），原有 8 条合成黄金集达到保真率 100%、归属率 100%。
- [x] **真实 B 站 AI 字幕难例评测基线（本地 `data/eval/real_hard_cases.json`，不随仓库分发）**：
  - 基于 4 份真实无标点 AI 字幕（含视频中插带货广告干扰、专家级瑕疵、客气话评价、预制菜质疑与 ASR 谐音错字）运行 `deepseek-chat` 真实评测：
    - Schema 合规率 **100.0%**，餐厅抽取 F1 **100.00%**，菜品抽取 F1 **90.48%**；
    - 情感分类准确率 **94.74%**，Macro-F1 **90.30%**，**踩雷误报为推荐率 0.00%**（混淆矩阵：推荐 11/11、一般 5/5、踩雷 2/3，1 例含蓄预制质疑判为"一般"，符合"宁轻勿重"边界）；
    - 原话保真率 **100.00%**，大模型幻觉率 **0.00%**，菜品-原话归属准确率 **100.00%**；中插带货广告 0 条误入菜品列表。
  - 诊断发现：`real_004` 中 DeepSeek 自动将 ASR 谐音菜名纠偏为正确写法，导致与按 ASR 原文标注的金标准字面匹配偏低（F1 0.60），后续真实评测集标注需同时记录标准菜名与 ASR 别名。
- [x] `tests/test_phase2_trust.py` 新增 4 个测试（分店消歧、原话对调捕获与评测报告），全套 **96/96 通过**。

### 2026-12-05 — Phase 2.0：写入幂等、跨城消歧与第②层来源可信基础

**完成内容：** 在多 UP 主扩量前补齐数据可靠性前置条件，并落地第②层来源可信（②a 诚实 + ②b 校准基础）。新增 `tests/test_phase2_trust.py`，全套单元测试扩充至 **92/92 全部通过**。
- [x] **三库写入幂等化**：
  - `src/models/entities.py` 新增 `make_review_id(up_master_id, dish_id, video_bvid)`（基于 UUIDv5 确定性主键）及 `Review.is_sponsored` / `sponsorship_signal`；
  - `PostgresStore.insert_review` 改为 `ON CONFLICT (id) DO UPDATE`，`VectorStore.insert` 改用 Milvus `upsert` 并以 `review.id` 为主键，重跑不再产生重复评价与重复向量。
- [x] **按餐厅推断城市 & 防止跨城误合并**：
  - `src/geocode/amap_client.py` 新增公共 `infer_city`；`PipelineRunner._infer_restaurant_city` 按"餐厅地址 → 视频标题 → 运行参数兜底"推断城市，避免 `--city 北京` 覆盖跨城探店餐厅；
  - `PostgresStore.find_restaurant_by_name` 在已知城市时不再降级为跨城全局匹配，防止同名异店误合并。
- [x] **②a 诚实：商业合作声明识别 (`src/evidence/sponsorship.py`)**：
  - 扫描标题、简介与字幕中的赞助/商单/受邀声明，带否定词窗口避免将"无广""绝非商单""自费探店"误判；
  - `summarize_dishes` / `classify_dish` 将商单评价排除出共识计票与红黑榜，仅商单菜品标为 `仅商单` / `sponsored_only`，同时在 MCP 返回值与 `CITATION_RULE` 中透明披露。
- [x] **②b 校准基础：菜系归一化与留一法同行一致率**：
  - `src/evidence/cuisine.py` 将自由文本菜系（如"淮扬菜""河鲜""潮汕牛肉火锅"）归一化至标准 `CuisineType`，并接入 `SchemaValidator`、`PipelineRunner`、餐后反馈与 UP 主画像；
  - `src/evidence/credibility.py` 实现剔除商单后的 `leave_one_out_agreement`（平票跳过），`Neo4jStore` 新增 `get_up_pairwise_agreement` 两两共同评价查询；
  - `get_up_taste_profile` 与 `scripts/trust_report.py` 集成 `peer_agreement`（标注仅作校准参考，不代表绝对真值）。

### 2026-10-24 — 餐后反馈回写：让北极星可以计算

**完成内容：** 补上纯数据层看不到餐后结果的闭环缺口。新增 MCP 工具 `report_dining_outcome`（唯一会写入数据的工具），让 Agent 代收餐后反馈，挂在具体的那条 UP 主说法上；新增可信度报告脚本，算出可核对率、北极星与 UP 主一致率。全套单元测试 **76/76 通过**。
- [x] **数据模型**：新增 `DiningOutcome`（`report_id`、`review_id`、`diner_verdict`、`note`、`reporter_id`）。食客判定与 UP 主判定用同一套标签，才能直接比较。
- [x] **存储**：新增 `dining_outcomes` 表（`init_tables` 自动建表，MCP Server 启动时也会执行）。同一匿名反馈者对同一条评价只保留最新一次；不传 `reporter_id` 时不去重。
- [x] **MCP 工具 `report_dining_outcome`**：
  - 入参 `outcome`（liked / neutral / disliked）。用 `review_ids` 定位说法（其他工具的返回值现在都带 `review_id`）；没有时用餐厅名 + 菜名，取每位 UP 主关于这道菜的最新说法。
  - 一顿饭验证几位 UP 主就记几行，共享一个 `report_id`：按说法算一致率，按顿算北极星。
  - 返回每条说法与食客判断是否一致，以及这些 UP 主当前的一致率。
  - Tool 描述要求只记录用户明确表达的感受，`note` 不写个人信息。
- [x] **反馈回到查询工具**：检索结果与餐厅证据里，收到过反馈的说法附 `diner_feedback` 分布；UP 主画像新增按菜系拆分的食客一致率，反馈少于 5 条时标"仅供参考"。可信度字段仍为"未计算"。
- [x] **`src/evidence/feedback.py`**：一致率（按 UP 主、按菜系）、北极星（按 `report_id` 计，只统计照推荐去吃的那几顿）、每条说法的反馈分布。
- [x] **`scripts/trust_report.py`**：输出可核对率、北极星与 UP 主一致率。
- [x] 新增 11 个测试，全套 **76/76 通过**。
- **还没有的**：真实反馈数据；写入鉴权；把食客一致率与留一法一致性合成可信度分。

### 2026-10-23 — 证据链落地与可信度复盘

**完成内容：** 按复盘结论把"可信"从文档落到接口：原话回查字幕并记录视频时间点，所有 MCP 返回值附出处，按 UP 主计票替代平均分，修正两处静默错误；PORTFOLIO 细化三层可信模型与产品形态边界推演。全套单元测试 **65/65 通过**。
- [x] **证据层 `src/evidence/`**：
  - `quotes.py`：原话回查字幕（精确匹配或容忍 ASR 错字的模糊匹配），对上的取字幕片段起点作为视频时间点，生成 B 站跳转链接；评测的保真度改为调用同一函数，离线与线上同一口径。
  - `consensus.py`：每位 UP 主对每道菜只算一票（重复评价只算一次），输出孤证/共识/争议；避雷判定要求至少一条踩雷原话已核验。
- [x] **数据模型**：`Review` 新增 `quote_verified`、`timestamp_seconds`、`video_published_at`（`init_tables` 自动迁移）；`PipelineTask` 新增 `verified_quote_count`；`UPMaster.credibility_score` 默认为空。
- [x] **MCP 工具**：
  - 检索结果按 `review_id` 回查出处（UP 主、视频链接带时间点、发布日期、`quote_verified`），并去掉重跑留下的重复原话。
  - 餐厅详情改为菜品级证据分布，不再输出平均分。
  - 餐厅对比优先比较共同评价者，任一家少于 3 条判定时不给结论（此前 1/1 好评会赢过 9/10）。
  - UP 主画像：`harshness_level`（"毒舌/真实"）改为中性的 `selectivity`，并返回推荐率基线；不再对外返回未计算的可信度 0.5。
  - 行程规划：把避雷菜和原话交给 LLM，温度降到 0.2，并删除 LLM 新增的餐厅、菜品与原话（此前要求 LLM 输出避雷菜、原话、人均，却没给它这些数据）。
  - 引用规范写进 Tool 描述。
- [x] **Pipeline**：
  - LLM 调用失败时标记 FAILED（此前被标为 STORED 并被断点续传永久跳过）。
  - Prompt 要求原话逐字摘录、去掉 LLM 无法知道的时间戳字段、写入"宁轻勿重"的判定口径。
  - 高德返回的"北京市"统一为"北京"；未传 `--city` 时向量库使用地理编码得到的城市，不再写入空城市。
  - 运行汇总输出可核对率。
- [x] **SchemaValidator**：非标准判定只按白名单映射（此前子串规则会把"不推荐""不好吃"判成推荐），其余记为"一般"并保留原值待复核。
- [x] **UP 主写入**：冲突时只更新名称，不再用默认值覆盖可信度、粉丝数与风格标签（PG 与 Neo4j）。
- [x] **回填脚本** `scripts/backfill_evidence.py`：用缓存字幕为已入库评价回填核验结果与时间点，可选补全发布日期；不调用 LLM，不产生重复评价。
- [x] **黄金集**改用虚构的餐厅与 UP 主并标注为合成样本（此前把手写的尖锐差评挂在真实 UP 主与真实餐厅名下）。
- [x] **文档口径校正**：去掉"首个"、自评五星（改为机制描述）、"数十种口语映射字典"、"规则准确过滤"、"三库 100% 一致写入"等无法证实的表述；架构愿景图加注"非当前实现"；412 处理从核心难点降为工程备注；proposal.md 加注被修正的判断；presentation.html 与 PORTFOLIO 同步。
- **对早期记录的更正：**
  - 2026-09-09 记录的"彻底根除'山居满陇'误配"不成立：在 `--city 北京` 下，该农家院得分 0.515，仍高于拒绝线 0.45，会被当作未核验结果采纳。根因是城市为运行级参数，待按餐厅推断城市。
  - 2026-09-09 记录的"针对 LLM 429 指数退避重试"：LLM 异常在客户端内部被吞掉，运行层的重试从未作用于 LLM（失败视频此前会被标为 STORED，本次已修复）。运行层重试实际只会因数据库异常触发，而评价写入尚不幂等。

### 2026-10-22 — 情感分聚合修正与可信度模型

**完成内容：** 修正多 UP 主菜品情感分聚合逻辑，锁定 MCP SDK 主版本，补充"三层可信模型"产品设计，全套单元测试扩充至 **39/39 全部通过**。
- [x] **菜品情感分改为真实均值**：原 `upsert_dish` 冲突时按 `(旧值 + 新值) / 2` 两两平均，结果依赖写入顺序（推荐/推荐/踩雷 得 0.0，踩雷/推荐/推荐 得 0.4，真实均值 0.27）；新增 `refresh_dish_sentiment`，每条评价落库后按该菜品全部评价重算均值，并同步到 Neo4j 菜品节点。
- [x] **锁定 `mcp>=1.0.0,<2`**：mcp 2.x 移除了低层 `Server.list_tools` 装饰器，未锁版本时全新安装的 MCP Server 无法启动。
- [x] **测试无需真实 API Key**：新增 `tests/conftest.py` 注入占位 Key。
- [x] **产品设计**：`PORTFOLIO.md` 新增第六章"三层可信模型"（抽取可信 / 来源可信 / 结果可信）与北极星指标。
- [x] 新增 2 个测试（均值重算 SQL、评价落库→重算→同步图谱的顺序），全套 **39/39 通过**。

### 2026-09-09 — MCP 核心工具体系进阶扩展 (MCP Tool Suite Expansion)

**完成内容：** 将 MCP Tool 扩充至 5 大工业级工具，实现跨店横向好评避雷对比、UP 主口味画像与排雷苛刻度分析、高德坐标感知的聚类行程规划，全套单元测试扩充至 **37/37 全部通过**。
- [x] **餐厅横向多维对比工具 (`compare_restaurants`)**：
  - 支持传入两家餐厅与目标城市进行多维深度 PK；
  - 聚合 UP 主探访列表、推荐/一般/踩雷分布、计算**好评率与避雷率**；
  - 自动提炼两家餐厅各自的招牌推荐菜（红榜）与踩雷菜品（黑榜），并给出高好评率优先与低避雷率安全选择建议。
- [x] **UP 主探店与口味画像工具 (`get_up_taste_profile`)**：
  - 联表查询 UP 主历史探店餐厅、评价记录与 Neo4j 评价图谱；
  - 统计探店城市足迹与常探**菜系偏好分布及占比**；
  - 依据其历史踩雷率量化评估其**排雷严苛度等级**（如“极高（毒舌/真实/排雷专家）”、“温和”等）；
  - 输出该 UP 主最具共识的盛赞必吃菜与公开踩雷菜品名录（附 UP 主原话语录）。
- [x] **行程规划工具地理感知升级 (`generate_food_tour_itinerary`)**：
  - 整合高德 POI 经纬度坐标（`latitude`, `longitude`）、行政区划及 `geo_verified` 核验标识；
  - 升级 Prompt 路线聚类指引：严格遵循就近聚类原则（同区或相邻街区餐厅编排进同一时段），彻底杜绝跨城两端折返跑。
- [x] **生产级启动容错与强校验 (`startup`)**：
  - 引入 `MCP_STRICT_STORAGE` 环境变量支持：默认环境优雅降级运行，生产严苛模式下若存储连接失败则抛出 `RuntimeError` 快速失败。
- [x] **单元测试与 CI 覆盖**：
  - 新增 `tests/test_mcp.py`（6 个测试），全面覆盖 5 大工具注册、餐厅 PK 逻辑、UP 主画像计算、高德经纬度注入与分发；
  - 全套单元测试从 31/31 扩充至 **37/37 全部通过**。

### 2026-09-09 — 生产级增量调度器与断点续传系统建设 (Pipeline Task State Machine & Resumption)

**完成内容：** 建立基于 PostgreSQL 的视频级 Pipeline 任务状态机，实现历史落盘视频秒级断点跳过、全生命周期阶段追踪、API 限流指数退避重试与 CLI 状态监控看板，全套单元测试扩充至 **31/31 全部通过**。
- [x] **任务生命周期状态机模型升级 (`src/models/entities.py`)**：
  - 新增 `TaskStatus(str, Enum)`：涵盖 `PENDING`, `PROCESSING`, `SUBTITLE_EXTRACTED`, `EXTRACTED`, `STORED`, `SKIPPED`, `FAILED` 状态；
  - 增强 `PipelineTask` 模型：支持由 `VideoInfo` 自动推导 `bvid`, `up_mid`, `title`，自动注入 `updated_at`，并实现字符串状态自动规范化校验器。
- [x] **存储层任务状态机持久化 (`src/storage/pg_store.py`)**：
  - `INIT_SQL` 与增量迁移增加 `pipeline_tasks` 表，记录阶段、重试次数、字幕来源、实体统计与错误信息；
  - 实现 `upsert_pipeline_task`（基于 `bvid` 冲突更新）、`get_pipeline_task` 与 `list_pipeline_tasks`；
  - 实现 `get_completed_bvids`：$O(1)$ 批量获取已完成视频，支撑极速断点续传过滤。
- [x] **调度器断点续传与弹性重试流转 (`src/pipeline/runner.py`)**：
  - 默认开启 `resume=True`，在批量处理前加载 `completed_bvids` 并将已存储视频标记为 `SKIPPED`，杜绝重复抽取与 Token 浪费；
  - 细粒度持久化 `init` -> `subtitle` -> `llm` -> `storage` -> `completed` 阶段流转；
  - 针对瞬时网络抖动和 API RateLimit（B 站 412 / LLM 429）实现指数退避重试保护（1s -> 2s -> 4s）；
  - `_save_report` 扩充输出状态机字段与实体计数。
- [x] **CLI 命令与状态监控面板升级 (`scripts/run_pipeline.py`)**：
  - 增加 `--resume / --no-resume`、`--max-retries` 选项；
  - 增加 `--status` 开关：直接查询并打印指定 UP 主的历史任务分布表格面板；
  - 终端运行摘要区分 `[STORED]`, `[SKIPPED]`, `[FAILED]` 徽标。
- [x] **单元测试全量通过**：
  - 新增 `tests/test_pipeline_state.py`（6 个用例），测试模型自动推导、状态规范化、SQL 构造、断点跳过与异常捕获；
  - 全套单元测试从 25/25 扩充至 **31/31 全部通过**。

### 2026-09-09 — 工业级 LLM 抽取 Eval 评测体系与黄金测试集建设

**完成内容：** 建立标准化 LLM 抽取 Eval 评测框架与黄金基准数据集，提供自动化 NER F1、情感混淆矩阵、原文引用保真度（Faithfulness）与幻觉率打分，全套单元测试扩充至 25/25 全部通过。
- [x] **黄金基准数据集沉淀**：
  - 打造 `data/eval/golden_dataset.json`，涵盖单店深度探店、多店扫街、暗讽踩雷反转、地域菜系细分等 8 类高难度探店切片样本；
  - 精标标准餐厅、菜品、正负面 Verdict 倾向与原文字幕引用片段。
- [x] **四维核心评测引擎实现 (`src/eval/evaluator.py`)**：
  - **实体识别指标 (NER)**：基于 RapidFuzz 模糊匹配计算餐厅与菜品的 Precision、Recall 和 F1-Score；
  - **情感三分类指标**：计算整体准确率 Accuracy、3x3 混淆矩阵以及 Macro-F1；专门建立**“踩雷误报为推荐率 (False Recommendation Rate)”**高危缺陷监控；
  - **保真度与抗幻觉率 (Faithfulness)**：基于字符连续性与模糊滑动检测 UP 主原话是否存在于原文字幕中，精准捕获 LLM 凭空捏造原话的幻觉；
  - **Schema 完备率**：统计 JSON 一次性合规解析率。
- [x] **评测 CLI 工具与自动报告生成 (`scripts/run_eval.py`)**：
  - 支持调用真实大模型（如 `deepseek-chat`）评测，支持 `--mock` 离线快速验证；
  - 基于 Rich 打造专业终端图表面板（综合指标表 + 混淆矩阵表）；
  - 自动输出 Markdown (`.md`) 与 JSON (`.json`) 格式的评测基准报告，适配 CI/CD 与开源 Showcase。
- [x] **单元测试与 CI 覆盖**：
  - 新增 `tests/test_eval.py`（5 个用例），测试完美匹配、漏检误检、情感错判、幻觉捕获与报告导出；
  - 全套单元测试从 20/20 扩充至 **25/25 全部通过**。

### 2026-09-09 — 基础筑基与数据治理（高德置信度门禁 + 实体去重聚合）

**完成内容：** 解决高德 POI 误匹配脏数据污染、实体菜品/餐厅去重断裂导致图谱共识失效、长文本字幕硬截断问题，全套单元测试扩充至 20/20 全部通过。
- [x] **高德 POI 置信度校验与优雅降级**：
  - 引入 `RapidFuzz` 计算文本相似度（Token Set Ratio / Partial Ratio / Ratio）；
  - 引入城市强约束校验（跨城施加 $-0.50$ 重罚，同城加成）与餐饮分类加成；
  - 建立三级置信度门禁：$\ge 0.70$ 高置信度采纳，$< 0.45$ 坚决拒纳错误 POI 并降级为城市中心坐标，彻底根除“山居满陇”匹配为农家院问题；
  - 实体模型与 PG 表结构扩充 `geo_verified` 标识。
- [x] **实体去重与知识图谱拓扑聚合**：
  - `dishes` 表新增联合唯一键约束 `CONSTRAINT uq_dishes_restaurant_name UNIQUE (restaurant_id, name)`；
  - 重写 `upsert_dish`：通过 `ON CONFLICT (restaurant_id, name) DO UPDATE` 平滑累加并平滑计算多 UP 主的情感分，`RETURNING id` 确保返回持久化唯一 ID；
  - 重构 `find_restaurant_by_name`：实现“同城精确 → 全局精确 → 同城模糊 → 全局模糊”的多级消歧匹配；
  - 修复 `runner.py`：统一使用持久化 ID 连接评价与 Neo4j 图节点，图谱真正具备多 UP 主共识能力。
- [x] **长文本处理能力扩充**：Prompt 字幕截断保护上限从 8,000 字符提升至 32,000 字符，释放长视频上下文。
- [x] **依赖与测试规范化**：
  - `pyproject.toml` 补齐 `psycopg[binary]>=3.1.0` 与 `rapidfuzz>=3.0.0`；
  - 新增 `tests/test_amap.py` 与 `tests/test_storage_dedup.py`，全套测试从 11/11 扩充至 **20/20 全部通过**。

### 2026-09-09 — GitHub 开源发布与规范化就绪

**完成内容：** 完成项目开源安全审计、配置规范化、旗舰级 README 打造并成功上线 GitHub。
- [x] **开源安全审计**：更新 `.gitignore`，隔离 `.env`、`data/`、`scratch/`、临时大文件与日志，零泄露真实凭据
- [x] **配置模版对齐**：同步 `.env.example`，补充 DeepSeek + OpenAI 双 API、高德地图 Key 与 PostgreSQL 5433 端口配置
- [x] **开源许可**：创建正式 MIT `LICENSE`（Copyright 2026 John Maxwell）
- [x] **开源旗舰级 README**：全新打造涵盖痛点四象限、竞品对比、系统全景 Mermaid 架构图、5 大核心攻坚亮点、MCP 配置与设计文档导航的顶级门面
- [x] **自动化测试验证**：`py311` 环境下 11/11 单元测试全部通过
- [x] **GitHub 仓库建立与推送**：成功创建并推送到官方仓库 [JohnMaxwell0123/FoodMCP](https://github.com/JohnMaxwell0123/FoodMCP)

### 2026-07-22 — 产品设计与架构材料整理

**完成内容：** 完成全套产品设计白皮书、一页纸架构概要与交互式演示材料。
- [x] `PORTFOLIO.md` — 产品设计白皮书（产品思维 + 架构设计 + 商业模式）
- [x] `SUMMARY.md` — 一页纸项目架构概要
- [x] `presentation.html` — 交互式产品演示页
- [x] `portfolio_pdf.html` — 打印版设计白皮书源文件

### 2026-05-18 — 完整 Pipeline 验证（含三库存储 + 高德地理编码）

**完成内容：** 全量 Pipeline 跑通，数据真实写入 PostgreSQL + Neo4j + Milvus，并集成高德 POI 地理编码。
- [x] **新增 `src/geocode/amap_client.py`**：高德地图 POI 搜索 + 地理编码，餐厅名+城市 → 标准化地址/经纬度，已集成进 `pipeline/runner.py`
- [x] **`pg_store.py` 迁移到 psycopg3**：解决 asyncpg 在 Windows 下的连接问题
- [x] 端到端验证（特厨隋卞）：60 视频采集 → 37/60 判定为探店视频 → 处理 2 视频 → **2 餐厅 + 11 菜品** 全部写入三库
- [x] 字幕缓存扩充至 11 个视频（`data/subtitles/`）
- [ ] **发现数据质量问题**：高德 POI 匹配存在误配风险 — "山居满陇" 被匹配到 "北京绿岗山居农家院"（平谷黄松峪乡，与实际上榜餐厅不符），需增加匹配置信度校验

### 2026-05-17 — LLM API 接入 & 端到端 Pipeline 验证

**完成内容：** 配置 DeepSeek + OpenAI 双 API，修复 settings 加载 Bug，成功跑通全链路。
- [x] **LLM/Embedding 双 API 架构**：LLM 走 DeepSeek (`deepseek-chat`)，Embedding 走 OpenAI (`text-embedding-3-small`)
- [x] **修复 `settings.py` .env 加载 Bug**：嵌套 BaseSettings 的 `model_config` 不继承父类 `env_file`，改用 `python-dotenv` 在模块加载时注入 `os.environ`
- [x] **新增 `EmbeddingSettings`**：独立于 LLMSettings，通过 `EMBEDDING_` 前缀读取环境变量
- [x] **`llm_client.py` 双 client 架构**：`self.client`(LLM) 和 `self.embedding_client`(Embedding) 独立配置
- [x] 端到端 Pipeline 验证通：特厨隋卞 → 2/2 视频成功 → 2 餐厅 + 11 菜品 + 详细评价
- [x] 修复 `run_pipeline.py` Windows GBK 编码bug（emoji → ASCII）

### 2026-05-02 — 全链路集成测试 & Bug 修复

**完成内容：** 运行单元测试，修复字幕提取 Bug，优化视频筛选器，完成采集→筛选→字幕端到端验证。
- [x] 单元测试全部通过（11/11）— `pytest tests/ -v`
- [x] **修复 `subtitle_extractor.py` 的 cid Bug**：`get_player_info()` 需要先调用 `get_info()` 获取 cid 参数
- [x] **优化 `video_filter.py` 关键词集**：新增 "好吃"、"网红"、"饺子"、"面馆"、"河鲜" 等关键词；新增新疆/东北等城市覆盖
- [x] 端到端集成测试通过：特厨隋卞（MID: 1462401621）→ 采集 30 视频 → 筛出 10+ 探店视频 → 成功提取 AI 字幕（156 片段，1425 字）
- [x] 确认 Cookie 仍然有效、curl_cffi 客户端正常工作
- [ ] **待解决**：部分 UP 主（品城记、大祥哥来了）视频列表返回空，可能是隐私设置或需要更新 Cookie

### 2026-04-26 — 部署本地数据库环境（Docker Compose）

**完成内容：** 编写 `docker-compose.yml`，成功部署并启动本地多数据库环境。
- [x] 编写 `docker-compose.yml`，集成 PostgreSQL 15、Neo4j 5 和 Milvus 2.4 (Standalone)。
- [x] 配置数据库环境变量（用户名、密码）并与 `.env` 文件保持一致。
- [x] 通过 Docker Desktop 成功启动 5 个容器（`food_postgres`, `food_neo4j`, `milvus-etcd`, `milvus-minio`, `milvus-standalone`），所有服务进入健康运行状态。
- [x] 完成数据库端口映射：PostgreSQL(5432), Neo4j(7474/7687), Milvus(19530/9091)。

### 2026-04-26 — 突破 B站 412 风控

**完成内容：** 安装 `curl_cffi` 后 `bilibili-api-python` v17.4.1 自动切换 TLS 指纹伪装客户端，成功绕过 B 站 412 WAF 拦截。
- [x] 安装 `curl-cffi>=0.15.0`，库自动注册并选择 `CurlCFFIClient`
- [x] 验证通过：视频信息、视频标签、UP 主视频列表、字幕接口均正常返回数据
- [x] 更新 `bilibili_client.py`：移除旧的 UA/Referer hack，增加 `curl_cffi` 启动检查
- [x] 更新 `pyproject.toml`：添加 `curl-cffi` 依赖
- [x] 增加请求间隔至 2 秒防止高频触发风控（连续请求仍可能 412）

### 2026-04-25 — 环境配置与 B站 API 风控排查

**完成内容：** 成功配置了 Python 3.11 conda 环境，安装了所有依赖，并排查了数据采集时的 B 站 412 拦截问题。
- [x] 完成了 `.env` 文件的创建并填入真实用户 B站 Cookie。
- [x] 在 `py311` conda 环境中完成了项目的所有基础依赖和开发依赖安装。
- [x] 编写了 `scripts/demo_bilibili.py` 独立测试脚本。
- [x] 确诊 `bilibili-api-python` 库因 TLS 指纹或缺少 `acw_tc` 被 B站 WAF 全面拦截（返回 412）。

### 2026-04-24 — 项目骨架搭建（对话 14fa3b77）

**完成内容：** 从零搭建了完整的项目代码框架，包含 8 个核心模块共 24 个文件。

#### ✅ Step 1: 项目基础设施
- [x] `pyproject.toml` — 依赖管理（bilibili-api, whisper, openai, neo4j, pymilvus, mcp 等）
- [x] `.env.example` — 环境变量模板（B站凭据/LLM API/数据库连接）
- [x] `.gitignore` — Git 忽略配置
- [x] `README.md` — 项目说明与快速开始指南
- [x] `config/settings.py` — Pydantic Settings 统一配置管理（子配置: Bilibili/LLM/Neo4j/PG/Milvus/Whisper）

#### ✅ Step 2: 数据模型定义
- [x] `src/models/entities.py` — 10+ Pydantic 模型
  - 核心实体: `Restaurant`, `Dish`, `UPMaster`, `Review`, `AspectReview`
  - 枚举: `Sentiment`(推荐/一般/踩雷), `CuisineType`
  - LLM中间模型: `ExtractedDish`, `ExtractedRestaurant`, `ExtractionResult`
  - Pipeline模型: `VideoInfo`, `SubtitleSegment`, `TranscriptResult`, `PipelineTask`

#### ✅ Step 3: B站数据采集模块
- [x] `src/collector/bilibili_client.py` — B站API封装（获取UP主视频列表、视频详情、标签、字幕信息），带 tenacity 重试
- [x] `src/collector/video_filter.py` — 探店视频智能筛选（关键词评分系统，正向/排除关键词，城市bonus，时长惩罚）
- [x] `src/collector/subtitle_extractor.py` — 字幕提取（CC字幕 > AI字幕 优先级选择，httpx下载，本地JSON缓存）

#### ✅ Step 4: ASR 转写模块
- [x] `src/transcriber/whisper_transcriber.py` — Whisper 集成（延迟加载模型，带时间戳输出，结果缓存）

#### ✅ Step 5: LLM 信息抽取模块
- [x] `src/extractor/prompts.py` — 3套Prompt模板（信息提取/查询改写/行程规划），PromptBuilder 工具类
- [x] `src/extractor/llm_client.py` — OpenAI兼容API客户端（chat + embedding + batch embedding），extract_from_transcript 高级方法
- [x] `src/extractor/schema_validator.py` — JSON提取（纯JSON/代码块/混合文本），数据清洗（verdict规范化），置信度评分

#### ✅ Step 6: 存储层
- [x] `src/storage/pg_store.py` — PostgreSQL（DDL初始化4张表+索引，asyncpg连接池，餐厅/菜品/UP主/评价 CRUD + upsert）
- [x] `src/storage/neo4j_store.py` — Neo4j 图数据库（约束初始化，MERGE节点，创建关系边，多UP主推荐查询，评价图谱查询）
- [x] `src/storage/vector_store.py` — Milvus 向量数据库（HNSW索引，COSINE相似度，元数据过滤，语义检索）

#### ✅ Step 7: Pipeline 编排
- [x] `src/pipeline/runner.py` — 端到端Pipeline（视频采集→筛选→字幕→LLM抽取→三库存储），运行报告JSON输出
- [x] `scripts/run_pipeline.py` — Click CLI入口（--up-mid / --city / --limit / --skip-store）

#### ✅ Step 8: MCP Server
- [x] `src/mcp_server/server.py` — 3个核心MCP Tool:
  - `search_dish_by_semantic_review` — 语义搜索菜品（向量检索+元数据过滤）
  - `get_restaurant_detailed_review` — 餐厅详细评价（PG+Neo4j联合查询）
  - `generate_food_tour_itinerary` — 美食行程规划（LLM生成）

#### ✅ 测试
- [x] `tests/test_collector.py` — VideoFilter 单元测试（5个用例）
- [x] `tests/test_extractor.py` — SchemaValidator 单元测试（6个用例）

---

## 📂 当前项目结构

```
foodrecomandation/
├── config/
│   ├── __init__.py
│   └── settings.py                # Pydantic Settings 配置
├── src/
│   ├── models/
│   │   └── entities.py            # 所有数据模型
│   ├── collector/
│   │   ├── bilibili_client.py     # B站API
│   │   ├── video_filter.py        # 视频筛选
│   │   └── subtitle_extractor.py  # 字幕提取
│   ├── transcriber/
│   │   └── whisper_transcriber.py # ASR转写（尚未接入流水线）
│   ├── extractor/
│   │   ├── prompts.py             # Prompt模板
│   │   ├── llm_client.py          # LLM客户端（DeepSeek + OpenAI 双API）
│   │   └── schema_validator.py    # Schema校验
│   ├── evidence/
│   │   ├── quotes.py              # 原话核验、视频时间点、跳转链接
│   │   ├── consensus.py           # 按 UP 主计票：孤证/共识/争议
│   │   └── feedback.py            # 餐后反馈汇总：一致率、北极星
│   ├── eval/
│   │   └── evaluator.py           # 抽取评测（实体F1/混淆矩阵/保真度）
│   ├── geocode/
│   │   └── amap_client.py         # 高德地图 POI 搜索 & 地理编码
│   ├── storage/
│   │   ├── pg_store.py            # PostgreSQL（psycopg3）
│   │   ├── neo4j_store.py         # Neo4j
│   │   └── vector_store.py        # Milvus
│   ├── pipeline/
│   │   └── runner.py              # Pipeline编排（含原话核验与地理编码）
│   └── mcp_server/
│       └── server.py              # MCP Server（6个Tool：5个查询 + 1个回写）
├── scripts/
│   ├── run_pipeline.py            # CLI入口
│   ├── run_eval.py                # 抽取评测CLI
│   ├── backfill_evidence.py       # 为已有评价回填证据字段
│   ├── trust_report.py            # 可信度报告：可核对率、北极星、UP主一致率
│   └── demo_bilibili.py           # B站API独立测试脚本
├── tests/                         # 单元测试（76个）
├── data/
│   ├── subtitles/                 # 字幕缓存（11个视频）
│   ├── extractions/               # Pipeline 运行报告
│   └── pipeline.log               # 运行日志
├── docker-compose.yml             # PG + Neo4j + Milvus 一键部署
├── pyproject.toml
├── .env.example
├── .gitignore
├── README.md
├── proposal.md                    # 项目计划书
├── PORTFOLIO.md                   # 产品设计白皮书
├── SUMMARY.md                     # 一页纸项目概要
├── presentation.html              # 交互式演示页
└── portfolio_pdf.html             # 打印版设计白皮书
```

---

## ⏭️ 待完成工作（优先级排序）

### 🔴 高优先级（下一步）
- [x] 创建虚拟环境并安装依赖 (`pip install -e ".[dev]"`) — *已在 conda py311 环境完成*
- [x] 配置 `.env` 文件（填入真实的B站凭据） — *已完成*
- [x] 绕过 B 站 412 风控 — *已通过安装 `curl-cffi` 解决*
- [x] 运行单元测试验证核心逻辑 (`pytest tests/ -v`) — *11/11 通过*
- [x] 部署本地数据库（Docker Compose: PostgreSQL + Neo4j + Milvus）
- [x] **配置 LLM API Key** — *已完成：DeepSeek (LLM) + OpenAI (Embedding) 双 API*
- [x] **端到端 Pipeline 验证** — *已完成：--skip-store 模式跑通*
- [x] **完整 Pipeline 含数据库存储** — *已完成：2/2 视频成功写入 PG + Neo4j + Milvus*
- [x] ~~修复 Windows 兼容性：pg_store 从 asyncpg 迁移到 psycopg3~~ — *已完成（05-18）*
- [x] **集成高德地理编码** — *已完成（05-18），餐厅自动补全地址/经纬度*
- [x] **修复高德 POI 误匹配** — *已完成（09-09），RapidFuzz 相似度核验 + 城市强约束 + 三级门禁与降级*

### 🟡 中优先级
- [ ] 选定 3-5 个目标UP主进行试采集
- [x] 端到端 Pipeline 调试（先用 `--skip-store` 模式） — *已完成*
- [x] 构建 Ground Truth 黄金测试集与 LLM 自动化 Eval 评测脚本 — *已完成（09-09）*
- [ ] LLM 提取 Prompt 调优（基于实际字幕数据）
- [x] 实现 Pipeline 任务持久化与断点续传机制 (--resume) — *已完成（09-09）*

### 🟢 低优先级（Phase 2）
- [x] **编写集成测试** — *已完成（`tests/test_integration_e2e.py` 有状态全链路 E2E + `@pytest.mark.integration` 真实三库探针）*
- [ ] 实现 Airflow/Celery 定时任务
- [x] 扩展 MCP Tool（compare_restaurants, get_up_taste_profile 等） — *已完成（09-09）*
- [x] **补齐 B 站视频音频流下载器与 Whisper 转写闭环** — *已完成（12-05，通过 `--whisper-fallback` 开启）*

---

## 🔧 技术债务 & 已知问题
- ~~**已解决**：B站 412 风控 — 安装 `curl-cffi` 后自动使用 `CurlCFFIClient` 绕过 TLS 指纹检测~~
- ~~**已解决**：`subtitle_extractor.py` 的 `_get_subtitle_list` 缺少 cid 参数导致字幕提取失败~~
- ~~**已解决**：asyncpg 在 Windows 下连接 PostgreSQL 失败 — 已迁移到 psycopg3 并补充 pyproject.toml 声明~~
- ~~**已解决**：本地 Windows PostgreSQL 与 Docker PostgreSQL 端口 5432 冲突 — 改用 5433~~
- ~~**已解决**：高德 POI 匹配误配（"山居满陇" → 农家院）— 已引入 RapidFuzz 相似度门禁 + 城市强约束校验 + 城市中心优雅降级~~
- ~~**已解决**：菜品与餐厅去重断裂 — `dishes` 表建立 `(restaurant_id, name)` 联合唯一索引与评分聚合，`runner.py` 全链路统一使用持久化 ID~~
- ~~**已解决**：长视频字幕 8000 字符硬截断 — 已提升至 32000 字符保护上限~~
- ~~**已解决**：`vector_store.py` 的 EMBEDDING_DIM 硬编码为 1536 — 已在 settings.embedding.dimension 中动态读取配置~~
- ~~**已解决**：Pipeline 缺少断点续传机制 — 已实现 pipeline_tasks 状态持久化、--resume 断点跳过与指数退避重试~~
- ~~**已解决**：MCP Server 的 startup 中数据库连接失败只是 warning — 已引入 MCP_STRICT_STORAGE 强校验环境变量开关~~
- ~~**已解决**：LLM 调用失败的视频被标为 STORED 并被断点续传永久跳过 — 现标记 FAILED，下次运行自动重试~~
- ~~**已解决**：字幕时间戳在交给 LLM 前被丢弃，"可跳转验证"无法成立 — 现由原话回查字幕得到时间点~~
- ~~**已解决**：不传 `--city` 时向量库城市为空 — 现使用地理编码得到的城市~~
- ~~**已解决**：评价写入不幂等 — 已引入确定性 UUIDv5 主键（`make_review_id`），PG 改用 `ON CONFLICT (id) DO UPDATE`，Milvus 改用 `upsert`~~
- ~~**已解决**：餐厅跨城误合并 & 城市仅作为运行级参数 — `find_restaurant_by_name` 已知城市时严格同城消歧；Pipeline 按餐厅地址与标题优先推断城市~~
- ~~**已解决**：合作声明未落库 — 新增 `detect_sponsorship`（含否定词防误判），商单排除出共识但透明披露~~
- ~~**已解决**：同城同名分店去重 — 新增分店后缀解析与 `branches_conflict` 过滤，模糊匹配不再合并不同分店~~
- ~~**已解决**：保真度只核验"有没有说过"不核验菜品归属 — 新增 `check_dish_attribution` 与评测指标 `dish_attribution_rate`（待进一步接入 Pipeline 入库标记）~~
- ~~**已解决**：黄金集仅含合成样本 — 已在本地基于 4 份真实 AI 字幕运行首轮 `deepseek-chat` 评测（Macro-F1 90.30%、踩雷误报推荐率 0.00%、归属率 100.00%）；待扩充更多 UP 主与含蓄差评样本~~
- ~~**已解决**：Whisper 兜底未接入 — 已新增 `BilibiliAudioDownloader` 并通过 `--whisper-fallback` 接入 Pipeline~~
- ~~**已解决**：餐后反馈没有鉴权 — 已补充 `MCP_FEEDBACK_TOKEN`、`MCP_FEEDBACK_REQUIRE_REPORTER_ID` 与 `MCP_FEEDBACK_MAX_PER_HOUR` 滑动窗口限流（默认宽松兼容本地 stdio）~~
- **注意**：高频请求（连续多个 UP 主无间隔）仍可能触发 412，需保持 ≥2s 请求间隔
- **注意**：部分 UP 主视频列表可能返回空（隐私设置或 API 限制），需要在 Pipeline 中做容错处理
- `neo4j_store.py` 中的 MERGE 关系查询在大数据量下可能需要优化索引

---

## 📌 重要设计决策记录
1. **三库架构**: PostgreSQL(结构化元数据) + Neo4j(关系图谱) + Milvus(向量检索)
2. **字幕优先级**: CC字幕 > AI自动字幕 > Whisper ASR
3. **LLM输出校验**: 支持纯JSON / ```json代码块 / 混合文本三种格式的提取
4. **Verdict规范化**: 非标准评价（如"好吃推荐""太差了"）自动映射为 推荐/一般/踩雷
5. **MCP协议**: 使用 mcp-python 官方SDK，通过 stdio_server 通信
6. **双API架构**: DeepSeek (`deepseek-chat`) 做 LLM 抽取 + OpenAI (`text-embedding-3-small`) 做 Embedding，成本与效果平衡
7. **地理编码**: 高德 POI 搜索补全餐厅地址/经纬度（餐厅名+城市 → 标准化坐标），为行程规划 Tool 提供地理数据
8. **PG 驱动**: asyncpg → psycopg3（Windows 兼容性），连接端口 5433 避开本地 PG 冲突
9. **任务状态机与断点续传**: PostgreSQL `pipeline_tasks` 表记录阶段与重试，默认 `--resume` 秒级跳过已落盘视频，并在网络抖动/限流时启用指数退避重试保护。
10. **MCP 核心工具体系**: 扩充至 5 大工业级 Tool，支持跨店横向评价对比、UP 主口味偏好与排雷严苛度画像、以及基于高德真实 POI 坐标就近聚类规划的美食路线。
11. **证据优先**（2026-10）: 原话必须能对回字幕，时间点由字幕而非 LLM 给出；不输出平均分，按 UP 主计票并标注孤证/共识/争议；负面结论要求原话已核验；所有 MCP 返回值附出处。详见 PORTFOLIO 第六章。
12. **餐后反馈挂在说法上**（2026-10）: 反馈记在具体的那条 UP 主评价上，而不是餐厅上；一顿饭验证多条说法时共享 `report_id`。同一份数据既能算 UP 主在各菜系上的一致率，也能按顿算北极星。MCP 工具里只有它写入数据。详见 PORTFOLIO 第六章。
