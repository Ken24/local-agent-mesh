# local-agent-mesh: Development Plan — Local Multi-Agent Search & Fallback System

> `docs/initial_plan.md`（初期案）をベースに、Claude Codeとのレビューを経て確定した開発計画・開発ジャーナル。実装時はこちらを正とする。初期案は経緯記録として残置。

## 1. プロジェクト概要

### 1.1 背景と目的
クラウド型AI（Gemini等）のWeb検索不具合・レート制限時のバックアップソリューションとして、ローカルLLMを中核としたマルチエージェントシステムを構築する。日常的な調査（業務リサーチ、子供向けレシピ、周辺スポット検索など）をローカルLLMで自律処理し、外部APIコール量やトークン消費の実態を一元的に可視化・最適化することを目的とする。

### 1.2 コア要件
* **ローカル推論優先**: LM Studio（Gemma 4 26B A4B、MoEモデル / OpenAI互換API）を推論ハブとし、固定費ゼロベースで運用する。スループットはLM Studio上で検証済み。
* **専門エージェントによる分業**: 検索、分析、栄養・レシピ、地図、品質保証の5エージェントを協調動作させる。
* **ハイブリッドフォールバック**: 回答品質や信頼度が低い場合のみ、Claudeを呼び出して品質を担保する。
* **フルスタック可視化**: LLMのトークン数に加え、非LLM外部API（Serper, Maps等）の実行回数・推定コストを Langfuse 上で一元追跡する。
* **コスト上限の強制**: 月次/日次のコスト上限に達した場合、Claude Fallbackを自動的に無効化する（ハードブロック）。
* **運用前提**: 本システムはGeminiの外部検索機能が利用不可の場合の代替手段として使う。したがって**利用時は必ずユーザーがLM Studioを事前に起動している**ことが前提となり、LM Studio自体の障害検知・自動フォールバック機構は設計上不要とする（詳細は2.5節）。
* **インターフェース**: Chainlit（Webベースのチャットインターフェース）。CLIではない（詳細は2.9節）。

---

## 2. アーキテクチャ決定事項（背景・理由つき）

初期案（`initial_plan.md`）からの主要な方針転換とその理由を記録する。

### 2.1 Claudeモデル選定
* **初期案**: QA判定・Fallback共通で `Claude 3.5 Sonnet` を使用
* **指摘**: 2026年8月時点で3.5 Sonnetは現行ラインナップ外
* **結論**: QA判定（軽量な合否判定）には `claude-haiku-4-5`、Fallback（品質担保・再生成）には `claude-sonnet-5` を採用
* **不採用**: `claude-opus-5` — 個人ユース規模ではコスト対効果が過剰と判断し、初期実装では見送り。高難度クエリ専用の上位フォールバックとして将来的に検討の余地あり
* ⚠️ **既知の限界**: `claude-sonnet-5` の導入価格（$2/$10 per MTok）は2026-08-31までの時限措置。それ以降は通常価格（$3/$15）になるため、CostGuardのコスト計算ロジックを更新する必要がある

### 2.2 QA評価方式：ホリスティックスコア vs 構造化チェック分解
* **初期案**: 1〜5点のホリスティックスコアでLLMに自己評価させる
* **懸念**: ローカルLLM（特に同系統モデル）による自己評価は自己贔屓バイアス・閾値の不安定さが出やすい
* **不採用**: 単一の点数のみで合否判定する方式
* **採用**: `factual_grounding` / `constraint_satisfied` / `hallucination_flag` / `citation_check` の4項目（bool）+ `reasoning`（必須）に分解した構造化チェック（3.1節参照）
* **理由**: 個別チェックの方が再現性が高い。本用途ではfalse negative（品質問題の見逃し）のコストがfalse positive（不要なFallback発動＝コスト増のみ）より高いため、閾値は厳しめに倒し、いずれか1項目でもFalse/hallucination検知でFallbackへルーティングする
* ⚠️ **既知の限界**: 構造化してもローカルLLMの主観評価に依存する点は変わらない。実運用でのFallback発動率をLangfuseで継続監視し、チェック項目・閾値自体を見直す想定（未実施）

### 2.3 コスト超過時の挙動：警告のみ vs 段階確認 vs ハードブロック
* **検討した選択肢**: (a) 警告ログのみで動作継続 (b) 警告閾値到達で通知、ハード上限到達でユーザーに継続確認 (c) ハード上限到達で自動的にClaude呼び出しを無効化
* **採用**: (c) ハードブロック方式
* **理由**: 個人ユースで固定費ゼロベースの運用が目的のため、誤課金リスクをゼロにすることを優先。(b)の対話確認方式は非対話的な実行（バッチ的な使い方）に対応しづらく不採用

### 2.4 状態永続化：実行履歴 vs 会話継続 vs 両方
* **採用**: 両方実装する。LangGraphの `SqliteSaver` によるマルチターン会話継続と、`query_history` テーブルによる監査ログを分離して持つ
* **理由**: 「グラフの内部状態（機械可読）」と「人間が参照する実行履歴（監査・振り返り用）」は関心事が異なり、どちらか一方では要件を満たさないと判断した
* **会話継続の中身（実装時に確定）**: 単なるセッション復帰ではなく、**真のフォローアップ質問対応**とする。`AgentState`に`conversation_history`（`Annotated[list[ConversationTurn], operator.add]`）を追加し、Router/各エージェントが過去のターンを踏まえられるようにする。これに伴い、Routerノードは毎ターンの実行冒頭で`conversation_history`以外の一時フィールド（`route`, `qa_evaluation`, `degraded`等）を明示的にデフォルト値へリセットする契約とした（checkpointerが前ターンの状態をマージするため、リセットを怠ると値が漏れる）
* ⚠️ **既知の限界**: 実装コストは増える。個人ユースで本当に両方必要かはPhase 3実装後に再評価する

### 2.5 LM Studio障害時のフォールバック機構：不要と判断
* **指摘**: 初期レビューで「LM Studioダウン時の扱いが未定義」との指摘があった
* **結論**: 本システムはGeminiの外部検索機能が使えない場合の代替手段として使う運用のため、利用開始時点で必ずLM Studioが起動している前提が成立する。よって障害検知・自動フォールバックは実装しない
* **整合性**: 1.2節のコア要件に運用前提として明記済み

### 2.6 設定管理：`.env` と `config/*.yaml` の分離
* **経緯**: セッション内の初期実装で `COST_WARN_THRESHOLD_USD` 等のパラメータを誤って `.env` に置いていたが、グローバル運用ルール（シークレット・環境固有値は`.env`、コード変更なしに調整したいパラメータは`config/*.yaml`に分離する）に反するため本レビューで修正
* **採用**: `.env` にはAPIキー・エンドポイント等の環境固有値のみを残し、Claudeモデル名・CostGuard閾値・キャッシュTTL等は `config/default.yaml` に移動（詳細は3節）
* **実装時の補足**: `settings.secrets` / `settings.tunable` の2名前空間に分けて`Settings`モデルを構成し、フラットにマージしない設計とした（`.env`由来か`config/*.yaml`由来かをコードレベルで判別できるようにし、同じ混入ミスの再発を防ぐため）

### 2.7 Langfuse：必須(fail-fast) + 外部クラウド利用
* **検討**: docker-composeによる自己ホストは初期案で「任意」としていたが、実装着手時に改めて確認
* **採用**: Langfuseは**必須**とし、外部の管理型Langfuseクラウド（日本リージョン、`jp.cloud.langfuse.com`）を利用する。起動時に`auth_check()`で疎通確認し、失敗時は起動時エラーで停止する（自己ホストのdocker-compose構成は当面不要）
* **理由**: 個人ユースでLangfuseを都度自前で立ち上げる運用コストを避けつつ、「計測の抜け漏れを防ぐ」というグローバル運用ルール（設定は起動時バリデーション、実行時まで持ち越さない）を優先した
* ⚠️ **APIバージョンの補足**: 本ドキュメント3.6節で当初参照していたAPIスニペット（`langfuse_context.span()`等）はv2系。実際にインストールされているのは`langfuse==4.14.4`（OTelベースのv4）で、`get_client().start_as_current_observation(...)` + `.update(...)`が実際のAPI。`src/telemetry.py`はv4準拠で実装済み

### 2.8 Router→Manager化：単一エージェント前提からマルチエージェント協調ループへ
* **背景**: 当初のRouterは「クエリを4カテゴリに単一分類し、1エージェントだけ呼ぶ」設計だった。しかし実運用を想定すると、Analystが外部データ不足に気づいてもResearcherに依頼する手段がない、Researcherの調査結果を踏まえてNutritionistがレシピを考える、といった専門エージェント間の連携ができないという制約が明らかになった
* **検討した選択肢**: (a) ループ継続の可否をQAに判定させる方式 (b) Manager自身が自己判断する方式（ただしコード側でmax_loops到達時に強制finalizeするガードを併用） (c) 最終QA不合格時にさらにManagerへ差し戻し続ける方式
* **不採用**: (a) QA主導方式 — QAは「今の回答が合格か」の判定に特化させたいノードであり、次にどのエージェントを呼ぶべきかという計画能力とは関心事が異なるため混在させなかった。(c) 際限ない差し戻し — Manager finalizeで拾えないQA不合格（＝ローカルLLMの再生成では解決しない性質の問題）が無限ループする恐れがあるため不採用
* **採用**: (b) Manager主導のループ（コード側の`max_loops`ハードキャップ併用）。ルーティングは以下の4段構成に拡張した:
  1. **Managerループ**: Managerが最大`config/default.yaml`の`manager.max_loops`（デフォルト3）回まで専門エージェントを呼び、毎回「追加調査が必要か/十分か」を自己判断する。1周目は必ずいずれかのエージェントを呼ぶ（分類自体は旧Routerと同じ役割）。`max_loops`到達時はLLMの判断を待たずコード側で`finalize`へ強制する（`nutritionist.py`の`_flag_ng_keywords`と同種の、プロンプト任せにしない防御的ガード）
  2. **QA確認**（1回目）: 蓄積された回答をQAが評価
  3. **Manager finalize**: QA不合格の場合のみ、QAの懸念点を踏まえてManagerがローカルLLMで最終回答を1回だけ再生成する（新規エージェント呼び出しはしない）
  4. **QA最終ジャッジ**（2回目）: 合格ならそのまま確定。ここでも不合格なら、既存のCostGuard→Claude Fallback/Degraded（2.3節のハードブロック方式）へそのまま接続する（変更なし）
* **状態設計上の注意点**: `agent_calls`/`citations`は「このターン内で累積し、次ターン開始時に空へリセットする」フィールドのため、LangGraphの`operator.add`リデューサは使わず、各ノードが`state.xxx + [新規分]`を明示的に返す方式にした（`operator.add`だと空リストでのリセットが効かず、前ターンの値が残ってしまうため）。また、Managerはターン内で複数回呼ばれるノードになったため、旧Routerの「毎回無条件リセット」はできず、`loop_count == 0`を「新しいターンの開始」の代理指標として使っている
* ⚠️ **既知の限界**: Manager finalizeは1回・新規エージェント呼び出しなしの設計であるため、QAの懸念が「エージェントの再調査でしか解消できない」性質だった場合は結局Claude Fallbackに落ちる。ローカルLLM呼び出し自体は`$0`のためコスト増の主因はSerper呼び出し回数増とレイテンシであり、Claude Fallback発動率はむしろ下がる可能性があるが、実運用での発動率の変化は継続観察が必要（未実施）

### 2.9 インターフェース：CLI → Chainlit（Webチャット）
* **経緯**: `initial_plan.md`以来一貫してインタラクティブCLI（`main.py`）を前提にしていたが、真のフォローアップ質問対応（2.4節）を実装した結果、「複数ターンの会話を`thread_id`で維持する」というUX自体はチャットの形が自然に合うと判断。ユーザーからマルチターン継続を重視したチャットUIの要望があり再検討した
* **検討した選択肢**: (a) 対話ループでCLIのまま`thread_id`を維持し続ける方式 (b) Chainlitのようなチャット特化フレームワークでWeb UI化 (c) ゼロからのフロントエンド構築
* **不採用**: (a) — 実装コストは最小だが、ユーザーが希望する「チャットらしい体験」（履歴サイドバー、マルチセッション等）には別途UIを被せる必要があり、結局(b)の価値に近づける。(c) — 個人ユースのツールにフルスクラッチのフロントエンドは過剰投資
* **採用**: (b) Chainlit。理由: `dev_plan.md`のコア要件（1.2節）にCLI/スクリプト実行・ヘッドレス運用への言及は元々なく、CLI固有の利点（自動化・非対話実行・サーバー非依存）はこのプロジェクトの要件に含まれていなかったため、CLIへのこだわりを持つ理由がないと判断
* **影響を受ける既存設計**:
  - 旧`history`/`show`CLIサブコマンド計画（7節）は不要。Chainlitのセッション/履歴表示機能で代替する。ただし監査用の`query_history`テーブル自体はバックエンドとして引き続き記録する
  - CostGuardの「CLI上に警告バナー表示」（3.3節）は「UI上に常時表示」に一般化する（後述）
  - `main.py`という単一のCLIエントリーポイント前提を、Chainlitの`@cl.on_message`等のイベントハンドラでグラフを呼ぶ形に置き換える
* **追加要件（実装時に確定）**: CostGuardの警告/ハードブロック状態は、発火した瞬間の1メッセージとしてではなく、**セッション中は常時ユーザーに見える形**で表示する。ChainlitのCustomElement/Header等の永続UI要素は、リフレッシュ/`on_chat_resume`時に表示が消える既知バグが複数報告されている（GitHub issue #2338, #2263, #2576等）ため採用せず、**毎ターンの応答後に`cost_guard.check()`を独立して呼び、条件を満たす限り毎回の応答メッセージ先頭に警告文を付与する**方式にした（`src/app.py`の`on_message`）。グラフ内部の`cost_guard_check_node`はQA不合格時のFallbackゲート専用で、QAが1発合格した場合は通らないため、UI表示用にはこの独立チェックが必要
* **スレッド履歴機能の要否**: ユーザーから「複数の過去会話を一覧から選んで再開したい」という明示要件があったため、Chainlit標準の全機能版（サイドバーからスレッド一覧・再開）を採用。詳細は2.11節

### 2.10 Langfuseトレースのクエリ単位グルーピング（`propagate_attributes`）
* **発見の経緯**: 実装済みの`traced_call()`（各LLM/ツール呼び出しをラップ）が、`graph.invoke()`全体を包むトップレベルのtraceを一切持たないことが判明。Langfuse v4はOTelベースで、明示的な親spanがない限り`start_as_current_observation()`は毎回独立したtraceを作るため、1クエリ内でManagerが複数回判断し複数エージェントを呼んでも、Langfuse上ではバラバラの無関係なtraceとして表示されてしまう状態だった
* **採用**: `graph.invoke()`の呼び出し箇所（Chainlitの`@cl.on_message`ハンドラ）で、1クエリを1つのトップレベルspanとして開始し、その中で`propagate_attributes(session_id=thread_id, trace_name="query")`を使う
  ```python
  with langfuse.start_as_current_observation(name="query", as_type="span"):
      with propagate_attributes(session_id=thread_id, trace_name="query"):
          result = graph.invoke(state, config=...)
  ```
  - 外側のspanが「1クエリ＝1trace」を作る
  - `session_id=thread_id`により、同一会話（マルチターン）の複数クエリをLangfuseの「セッション」機能でグルーピングできる（`thread_id`をそのまま流用）
* **理由**: `propagate_attributes`はLangfuse SDKが提供する、まさにこの用途（trace/session単位の属性伝播）向けの公式機構であり、自前でtrace_idを手動管理するより堅牢
* **実装済み**: `telemetry.py`の`traced_query(session_id)`として実装。`src/app.py`の`_run_query()`（`graph.invoke()`と同一の同期関数内）から使う。**重要な制約**: Langfuseのコンテキスト伝播はスレッドローカルなcontextvarに依存するため、「traceを開く」と「`graph.invoke()`を呼ぶ」は同一の同期関数の中で行う必要がある。Chainlitの`@cl.on_message`は非同期のため、`cl.make_async()`でこの同期関数ごとラップする設計にした

### 2.11 Chainlitのスレッド履歴：SQLite想定 → PostgreSQL + docker-compose
* **初期案**: `chainlit-sqlalchemy[sqlite]`というパッケージでSQLiteのまま実装する想定だった
* **判明した事実（実装時に発見。推測ではなく実機調査）**:
  1. `chainlit-sqlalchemy[sqlite]`はPyPIに実在しない（`uv add`で解決失敗）
  2. データレイヤー本体はChainlit本体(`chainlit==2.11.1`)に`chainlit.data.sql_alchemy.SQLAlchemyDataLayer`として同梱されているが、動作には別途`sqlalchemy`が必要
  3. 必要なスキーマ（`chainlit-community`リポジトリの`schema.sql`）は`UUID`・`JSONB`・`TEXT[]`というPostgreSQL固有の型を使っており、SQLiteには存在しない
  4. Pythonコード側（`sql_alchemy.py`）も`tags`カラムにPythonの`list`をそのままバインドパラメータとして渡しており、Postgresドライバ(asyncpg)による自動配列変換が前提。SQLite/aiosqliteではこの変換が効かず実行時エラーになる
  - つまりChainlit公式のSQLAlchemyDataLayerは実質PostgreSQL専用で、「SQLite対応」という情報はコミュニティ由来の不正確な情報だった
* **検討した選択肢**: (a) ローカルPostgreSQLをdocker-composeで追加 (b) 自前でSQLite向けのBaseDataLayer実装を書く (c) Chainlit標準の履歴UIを諦め、`query_history`テーブルから簡易的な一覧を自前で出す
* **採用**: (a) ローカルPostgreSQL + docker-compose。ユーザーの明示選択。Chainlit公式のデータレイヤーをそのまま使え、複数スレッドの一覧・再開機能がフル機能で動く
* **実装内容**:
  - `docker-compose.yml`: `postgres:16-alpine`。`docker/chainlit_schema.sql`（chainlit-communityから取得した実物）を`/docker-entrypoint-initdb.d/`にマウントし、コンテナ初回起動時に自動でテーブル作成
  - 接続情報は`.env`の`POSTGRES_USER`/`POSTGRES_PASSWORD`/`POSTGRES_DB`/`POSTGRES_HOST`/`POSTGRES_PORT`（`config.py`の`Secrets`に追加、`chainlit_database_url`プロパティで`postgresql+asyncpg://...`形式に組み立てる）
  - 実機で`create_user`/`get_user`等の実際のクエリ発行まで動作確認済み
* **`CHAINLIT_AUTH_SECRET`の扱い**: `Secrets`は`extra="forbid"`のため、Chainlit自身が内部で読む(このコードからは参照しない)値であっても、.env内の正規のキーとして宣言しないと起動時エラーになることを実機で確認。`chainlit_auth_secret: SecretStr`として`Secrets`に追加した（未使用でも宣言する）
* ⚠️ **既知の限界**: Postgresコンテナが常時起動している必要がある（`docker compose up -d`）。個人ユースでの「固定費ゼロ・運用の手間ゼロ」（1.2節）という当初方針からは若干後退するが、Dockerコンテナ自体の金銭コストは$0であり、ユーザーが複数スレッド履歴機能を明示的に希望したためのトレードオフとして許容
* **不具合の発見・修正（2026-08-26）**: スレッドをresumeして質問すると回答がライブ表示されず、リフレッシュしても復活しない不具合が発生。`chainlit run`のログに`UndefinedColumnError: column "defaultOpen" of relation "steps" does not exist`という警告（エラーではなくWARNINGログ止まり）が出ていたことから調査
  - **判明した事実（実機調査）**: `docker/chainlit_schema.sql`は`chainlit-community`から取得した特定時点のスナップショットに過ぎず、pinしている`chainlit==2.11.1`が実際に要求する`StepDict`（`.venv`内`chainlit/step.py`）と食い違っていた。`steps`テーブルに`defaultOpen`/`autoCollapse`/`command`/`modes`/`icon`の5カラムが不足しており、`default_open`/`auto_collapse`は`None`ではなく`False`がデフォルト値のため**毎回のメッセージ送信で必ずこのエラーが発生**し、全メッセージのPostgres永続化がサイレントに失敗していた（`sql_alchemy.py`の`execute_sql`が例外を`logger.warning`で握りつぶし再送出しない設計のため、アプリ自体はクラッシュせず気づきにくい）
  - **対処**: `docker/chainlit_schema.sql`の`steps`テーブルに不足5カラムを追加。開発環境では既存データを破棄可としてよかったため`docker compose down -v && docker compose up -d`で再初期化して解決を確認（本番相当のデータがある場合は`ALTER TABLE`での追加が必要）
  - **教訓**: `chainlit-community`のようなコミュニティ提供スキーマは、pinしているバージョンとのズレを前提に扱う。かつこの種のズレはChainlit側で起動時エラーではなくWARNINGログに握りつぶされるため、「起動ログにエラーが出ていない」だけでは正常動作の確認にならない。動作確認時はWARNINGログも見る必要がある

---

## 3. 技術スタック & ドメイン固有の前提条件

### 3.0 技術スタック

| レイヤー | 採用技術 / サービス | 用途・選定理由 |
| :--- | :--- | :--- |
| **Language & Env** | Python 3.13, uv | 基本開発環境、型安全な開発、高速な依存解決 |
| **UI** | Chainlit | Webベースのチャットインターフェース。CLIではない（2.9節） |
| **UI認証・スレッド履歴** | Chainlit `password_auth_callback` + `SQLAlchemyDataLayer` + PostgreSQL（docker-compose） | 複数スレッドの一覧・再開機能。ChainlitのデータレイヤーはPostgres専用（2.11節） |
| **Local LLM Host** | LM Studio (`http://localhost:1234/v1`) | Gemma 4 26B A4B（MoE / OpenAI互換APIエンドポイント） |
| **Orchestration** | LangGraph, Pydantic v2 | 状態管理（StateGraph）、型定義、構造化出力 |
| **Config（シークレット・環境固有値）** | pydantic-settings + `.env` | APIキー・エンドポイント。起動時バリデーション、`SecretStr`で誤ログ防止 |
| **Config（調整パラメータ）** | `config/default.yaml` | Claudeモデル名、CostGuard閾値、キャッシュTTL等。コード変更なしに調整可能にする（2.6節） |
| **Observability** | Langfuse (Docker Compose or Cloud) | トークン追跡、カスタムSpan/コスト算出、トレース可視化 |
| **Search API** | Serper API (Google Search / Places) | 高速・低コスト（$0.001/req）なWeb/位置情報検索 |
| **Fallback LLM** | Anthropic API (Claude) | QA判定時・高難度クエリの品質保証（2.1節） |
| **Retry** | tenacity | Serper/Anthropic API呼び出しの指数バックオフ |
| **Cache / Persistence** | SQLite | 検索・推論結果キャッシュ、会話状態(checkpointer)、実行履歴ログ。ChainlitのスレッドDB(PostgreSQL)とは別ファイル・別インフラ |
| **Logging** | 標準 `logging` | 構造化ログ出力、Langfuseと併用。起動時に有効な設定・モデルをINFOログへ出力する |

設定は両方とも起動時にスキーマ検証（pydantic）を通し、キー欠落や型不一致は起動時エラーにする（実行時まで持ち越さない）。

### 3.1 Execution Graph (Mermaid & State Transitions)

```mermaid
graph TD
    START([User Query]) --> Manager[Manager Agent<br/>LM Studio<br/>max 3 loops]

    Manager -->|call_agent: research| Researcher[Researcher Agent<br/>LM Studio + Serper API]
    Manager -->|call_agent: analyst| Analyst[Analyst Agent<br/>LM Studio Pure Inference]
    Manager -->|call_agent: nutrition| Nutritionist[Nutritionist Agent<br/>LM Studio + Guardrails]
    Manager -->|call_agent: map| MapAgent[Map Agent<br/>LM Studio + Serper Places]

    Researcher --> Manager
    Analyst --> Manager
    Nutritionist --> Manager
    MapAgent --> Manager

    Manager -->|finalize| QA[QA & Evaluator Agent<br/>LM Studio Judge]

    QA -->|checks passed| END([Final Response])
    QA -->|checks failed, 1st time| ManagerFinalize[Manager Finalize<br/>LM Studio, QAフィードバック反映]
    ManagerFinalize --> QA
    QA -->|checks failed, 2nd time<br/>manager finalize済み| CostGuard{CostGuard:<br/>予算内か?}

    CostGuard -->|Yes| Fallback[Claude Fallback Node<br/>claude-sonnet-5]
    CostGuard -->|No: ハードブロック| Degraded[ローカルLLM回答をそのまま返却<br/>品質未保証フラグ付与]

    Fallback --> END
    Degraded --> END
```

### 3.2 各サブエージェント仕様

#### 1. Manager Agent（分類・計画・マルチエージェント協調ループ）
* **Engine**: LM Studio (Gemma 4 26B A4B)
* **役割**: 入力クエリを分析し、呼び出す専門エージェントと具体的な指示をPydanticによる構造化スキーマで決定。最大`manager.max_loops`（デフォルト3）回まで、蓄積された他エージェントの結果を踏まえて追加のエージェント呼び出しを自己判断する（2.8節）。QA不合格時のフィードバック反映（Manager finalize、1回限り）も担う。

#### 2. Researcher Agent（Web調査）
* **Engine**: LM Studio + Serper API
* **役割**: 検索キーワードの最適化生成、Serper API（`/search`）実行、取得スニペットの要約・エビデンス抽出。
* **キャッシュ**: 検索クエリ+パラメータのハッシュをキーにSQLiteでキャッシュ（TTLは `config/default.yaml` の `cache.ttl_hours`、デフォルト24時間）。ヒット時はコスト`$0`としてLangfuse記録。
* **追跡**: Serper実行回数をLangfuseカスタムSpan（コスト `$0.001`）として記録。

#### 3. Analyst Agent（業務・ドメイン分析）
* **Engine**: LM Studio (System Prompt特化)
* **役割**: 外部API不要の純粋推論。論点分解、MECEフレームワーク、比較テーブル作成等の構造化ドラフトを生成。

#### 4. Nutritionist Agent（子供・家族レシピ）
* **Engine**: LM Studio (ガードレール適用)
* **役割**: 月齢に応じた食材サイズ、アレルギー・NG食材（刺激物、生もの等）の除外、調味料比率を遵守したレシピ生成。
* **ガードレール**: プロンプト制約およびPydanticバリデータによる安全判定。

#### 5. Map Researcher Agent（周辺・位置情報）
* **Engine**: Serper Places API（またはGoogle Maps Places API）+ LM Studio
* **役割**: 地域名・施設種別から場所情報を抽出。個人ユースの低コスト化のため、初期実装はSerper Places（`$0.001/req`）を優先利用。キャッシュ方針はResearcher Agentと共通。

#### 6. QA Agent & Fallback（品質管理）

自己評価は単一のホリスティックスコアではなく、複数の構造化チェック項目に分解する（2.2節の決定に基づく）。

```python
class QAEvaluation(BaseModel):
    factual_grounding: bool     # 検索結果の裏付けがあるか
    constraint_satisfied: bool  # ユーザー制約(月齢制限等)を満たすか
    hallucination_flag: bool    # 矛盾・捏造の疑いがあるか
    citation_check: bool        # 引用元スニペットとの整合性
    reasoning: str              # 判定根拠（必須。数値のみの判定を避ける）
```

* **Engine**: LM Studio 評価 ＋ Anthropic API (`claude-sonnet-5`, Fallback時)
* **ルーティング基準**: `hallucination_flag == True` または上記チェックのいずれかが `False` の場合、1回目はManager finalize（QAフィードバックを踏まえたローカル再生成）へ、Manager finalize済みでなお不合格ならCostGuardを経由してFallbackへルーティング（2.8節/3.4節）。

### 3.3 コスト管理 & 予算ガード（CostGuard）

`telemetry.py` に `CostGuard` を実装する（2.3節の決定に基づくハードブロック方式）。

* **累積管理**: SQLiteに日次/月次のコスト累積を記録（Claudeトークン代 + Serper $0.001/req等）。
* **設定**: `config/default.yaml` の `cost_guard.warn_threshold_usd` / `cost_guard.hard_limit_usd` / `cost_guard.period`。
* **警告閾値到達時**: ログ警告 + CLI上に警告バナーを表示。動作は継続。
* **ハード上限到達時**: QAノードでClaude Fallbackへのルーティングを強制的に無効化し、ローカルLLMのみの回答を返す。レスポンスに「コスト上限のため品質未保証」フラグを付与してユーザーに明示する。
* **Langfuse連携**: 上限到達イベントをカスタムSpanとして記録し、ダッシュボードで可視化する。

### 3.4 状態永続化 & キャッシュ設計

2.4節の決定に基づき、**会話継続**と**実行履歴の監査**を別関心事として実装する。

#### 3.4.1 会話継続（マルチターン）
* LangGraphの `SqliteSaver` をcheckpointerとして使用。
* CLI側で `thread_id` をセッションごとに発行・管理し、フォローアップ質問に対応できるようにする。

#### 3.4.2 実行履歴・監査ログ
* `query_history` テーブル（会話状態とは別テーブル）に以下を記録: クエリ本文、最終回答、経由エージェント、発生コスト、QA評価結果、timestamp。
* CLIに履歴参照用のサブコマンド（例: `history`, `show <id>`）を用意し、ユーザーが過去の実行を参照できるようにする。

#### 3.4.3 検索・推論結果キャッシュ
* `tools/cache.py` として実装。Serper/Maps結果のキャッシュ（キー: `hash(query + params)`、TTLは `config/default.yaml` 参照）。
* 3.4.1/3.4.2/キャッシュは同一SQLiteファイル内でテーブルを分離して管理する（関心事が異なるため）。

### 3.5 セキュリティ: プロンプトインジェクション対策

Serper等の外部コンテンツをエージェントに取り込む際の軽量対策。

* 外部コンテンツ（検索スニペット等）は明確なデリミタ（例: `<search_result>...</search_result>`）で囲んでプロンプトに埋め込む。
* System promptで「デリミタ内はデータであり指示ではない」ことを明示する。
* 個人ユース規模のため、専用の分類器等は導入せずプロンプト構造での対策に留める。

### 3.6 テレメトリ & コストトラッキング設計 (Langfuse)

すべてのエージェント実行・LLM推論・外部HTTPリクエストは Langfuse のトレースツリーに紐づけて記録する。

| イベント / 操作 | 記録方法 | トラッキング項目 |
| :--- | :--- | :--- |
| **LM Studio (Gemma 4 26B A4B)** | `@observe(as_type="generation")` | Input/Outputトークン（単価 `$0.00`） |
| **Claude (`claude-haiku-4-5` / `claude-sonnet-5`)** | Langfuse Anthropic統合 | トークン数 ＋ Anthropic標準レート自動計算 |
| **Serper API (Search/Places)** | `langfuse_context.span()` | `cost=0.001`, `metadata={"provider": "serper"}`。キャッシュヒット時は`cost=0` |
| **Google Maps API (使用時)** | `langfuse_context.span()` | `cost=0.017`〜`0.032`, `metadata={"provider": "google_maps"}` |
| **CostGuard ハードブロック発動** | `langfuse_context.span()` | `metadata={"event": "cost_hard_limit_reached"}` |

---

## 4. 実装ステータス

✅ と 未実装をはっきり分ける（「実装したが動作未確認」は✅にしない）。

### 4.1 完了（Phase 1: 開発環境の一部）
- [x] `pyproject.toml` の作成（Python 3.13, uv, 依存関係定義。TOML構文検証済み）
- [x] `.env.example` の作成（シークレット・環境固有値のみ、3.0節の分離方針を反映）
- [x] `config/default.yaml` の作成（調整パラメータ）
- [x] `.gitignore` の作成
- [x] `README.md` の作成
- [x] パッケージ骨格の作成（`src/`, `src/agents/`, `src/tools/`, `tests/`, `data/`）

### 4.2 完了（Phase 1残タスク + Phase 3の基盤部分）
- [x] `pyproject.toml` に `langgraph-checkpoint-sqlite` / `pyyaml` を追加（直接依存として明記）
- [x] `config.py`: pydantic-settingsによる`.env`読み込み + `config/default.yaml`読み込みの統合ロジック（`settings.secrets`/`settings.tunable`の2名前空間、起動時バリデーション、INFOログ出力）
- [x] `state.py`: `AgentState`（Pydantic BaseModel）、`QAEvaluation`、`ConversationTurn`（真のフォローアップ対応、2.4節）
- [x] `telemetry.py`: Langfuse初期化・認証チェック（`init_telemetry`）、`traced_call`、`CostGuard`（イベント単位SUM方式）
- [x] `persistence.py`: `get_connection`/`ensure_schema`/`get_checkpointer`（接続を分離）、`QueryHistoryStore`
- [x] `graph.py`: StateGraph配線（manager⇄専門エージェントのループ→qa→finalize、または qa→manager_finalize→qa→cost_guard_check→fallback/degraded→finalize→END）。`compiled.get_graph().draw_mermaid()`で3.1節の図(2.8節でManagerループ構成に更新済み)と一致することを確認済み
- [x] `prompts.py`: プロンプトインジェクション対策（`wrap_external_content`）、`recent_context`（コンテキスト長最適化）
- [x] ruff lint通過、`pytest --collect-only`で正常収集確認
- [x] `.env`の`LANGFUSE_HOST`キー名修正（ユーザー対応）。`init_telemetry()`による実際のLangfuse認証チェック（外部クラウドへの疎通）を確認済み
- [x] `tools/cache.py`: SQLiteベースの検索結果キャッシュ（`SearchCache`、provider+query+paramsのハッシュキー）
- [x] `tools/serper.py`: Serper API（Web検索）クライアント。実際のAPIキーで疎通確認済み（キャッシュヒット時に課金・HTTPなしで返ることも確認済み）
- [x] `llm_client.py`: LM Studio用の共有ヘルパー（`response_format`+JSON Schemaで構造化出力、`structured_completion`）
- [x] `context.py`: `AppContext`を`graph.py`から分離（agents/*.pyとの循環import回避）。`lm_studio_client`/`serper_client`/`anthropic_client`を保持
- [x] `agents/router.py`: ルーティング判定 + 毎ターンの一時フィールドリセット。✅ 実LM Studio（`google/gemma-4-26b-a4b`）で`RouterDecision`構造化出力の疎通確認済み（2026-08-23）。**2.8節の設計変更に伴い`agents/manager.py`へリネーム・拡張済み**（下記参照。旧`RouterDecision`はここまでの疎通確認の記録として残す）
- [x] `agents/manager.py`（2.8節、2026-08-23）: 旧router.pyを拡張し、`manager_node`（Manager主導のマルチエージェント協調ループ、`max_loops`到達時のコード側強制finalizeガード込み）と`manager_finalize_node`（QA不合格時のフィードバック反映、1回限り）を実装。✅ モックLM Studioクライアントで以下4シナリオをオフライン確認済み: (1) researcher→nutritionistの2周ループでcitations/agent_callsが正しく累積、(2) QA不合格→manager_finalize→QA再判定で合格、(3) QA不合格→manager_finalize→QA再判定でも不合格→CostGuard→Fallback/Degraded、(4) `max_loops`到達時にLLMの「もっと調べたい」という判断を無視してコード側で強制finalize。
  - ✅ **実LM Studio疎通確認済み（2026-08-23、Serperのみモック・Claudeは未呼び出し）**: 2クエリで確認。(a)「10ヶ月の子にはちみつレシピ」→ Managerが`nutrition`単独呼び出しを判断（`loop_count=1`）、nutritionistのNGキーワードガードレールが実際に発火（⚠️警告文を確認）、QAが1回で合格しfinalize。(b)「いちごの旬を調べてから離乳食レシピ」→ Managerが`research`単独呼び出しを判断、QAが**1回目は不合格→`manager_finalize_node`が実際に呼ばれてローカルLLMで回答を再生成→2回目のQAで合格**、という2.8節のQAフィードバックループ全体が実LLM上で自然発生し、意図通り動作することを確認（HTTPリクエスト数7回で計算上の想定と一致）
  - ⚠️ **既知の挙動**: 2回とも、Managerは単一エージェントへの委任（例: nutritionistに「調べた上で提案して」と一括指示）を選び、researcher→nutritionistのような**異なる専門エージェント間の実際のリレー**は実LLMではまだ観測できていない（researcher→nutritionistの連携自体はモックテストでは確認済み。ローカルモデルが「複合タスクを1エージェントに丸投げする」方を好む傾向があるため、今後別クエリでの追加観察が必要）
- [x] `agents/qa.py`: 構造化チェック評価（`qa_node`）、Claude Fallback（`fallback_node`）、Degraded（`degraded_node`）。✅ `qa_node`は実LM Studioで`QAEvaluation`疎通確認済み（意図的に危険な回答＋矛盾する引用を与え、`hallucination_flag=True`等を正しく検出することを確認）。`fallback_node`はクレジット追加後、実Claude（`claude-sonnet-5`）で応答生成・CostGuardへのコスト記録（`$0.004826`）まで確認済み（2026-08-23）
- [x] `tools/maps.py`: Serper Places クライアント（serper.pyと同一パターン）。⚠️実API疎通は未検証（Serper検索クォータ消費を避けるため。ロジックはresearcher/map_agentの通しテストで間接確認）
- [x] `agents/researcher.py`: 検索クエリ最適化 → Serper検索 → 回答合成（2段のLM Studio構造化出力）。✅ 実LM Studioで`SearchQueryPlan`/`ResearchSynthesis`とも疎通確認済み（Serper呼び出し自体はコスト回避のためダミー検索結果で代替）（2026-08-23）
- [x] `agents/analyst.py`: 外部API不要の純粋推論。✅ 実LM Studioで`AnalystOutput`疎通確認済み（2026-08-23）
- [x] `agents/nutritionist.py`: レシピ生成 + NGキーワードの機械的ガードレール（`_flag_ng_keywords`）。検出時は回答冒頭に警告文を付与するよう修正済み（オフラインテストで「ガードレールが計算されるが戻り値に反映されない」欠陥を発見・修正）。✅ 実LM Studioで`NutritionistOutput`疎通確認済み（`contains_allergen_warning=True`を正しく検出）（2026-08-23）
- [x] `agents/map_agent.py`: 場所検索クエリ最適化 → Serper Places → 回答合成。✅ 実LM Studioで`PlaceQueryPlan`/`MapSynthesis`とも疎通確認済み（Serper Places呼び出し自体はコスト回避のためダミー結果で代替）（2026-08-23）
- [x] `context.py`: `lm_studio_client`/`serper_client`/`maps_client`/`anthropic_client`を`AppContext`に集約
- [x] `graph.py`: 全10ノードを実装済み関数で配線（スタブ0件）。コンパイル確認済み
- [x] 6エージェント全てをモックLM Studio/tools クライアントでオフラインロジック検証済み（メッセージ構築・構造化出力の消費・状態更新dictの形）に加え、router/qa/analyst/nutritionist/researcher/map_agentの構造化出力を実LM Studioで疎通確認済み（2026-08-23、詳細は4.3節）

### 4.3 完了（Phase 4: Chainlit UI・インターフェース移行、2.9〜2.11節）
- [x] `docker-compose.yml` + `docker/chainlit_schema.sql`: PostgreSQL（`postgres:16-alpine`）。コンテナ初回起動時にスキーマ自動作成を実機確認済み（5テーブル）
- [x] `config.py`: `Secrets`に`chainlit_auth_secret`/`app_username`/`app_password`/`postgres_*`を追加、`chainlit_database_url`プロパティ実装
- [x] `telemetry.py`: `traced_query(session_id)`実装（2.10節）
- [x] `persistence.py`の`get_checkpointer`: `JsonPlusSerializer`に`AgentState`/`ConversationTurn`/`QAEvaluation`/`AgentCallRecord`を明示的に許可リスト化。実機で「将来ブロックされる」警告が出ることを発見し対処済み
- [x] `src/app.py`（新規）: Chainlitアプリ本体。`password_auth_callback`、`data_layer`、`on_chat_start`/`on_chat_resume`、`on_message`（`cl.make_async`で同期の`_run_query`をラップ、CostGuard状態を毎回チェックして警告文を応答に付与、`query_history.record`呼び出し）
- [x] `src/main.py`削除、`pyproject.toml`の`[project.scripts]`削除、`README.md`をChainlit起動手順に更新
- [x] 実機検証: `SQLAlchemyDataLayer`経由のPostgres接続・`create_user`/`get_user`の実クエリ発行、`chainlit run src/app.py`の起動（設定読込→Langfuse接続→サーバー起動→ログイン画面表示のログを確認）、HTTPレベルでの`/auth/config`応答確認、`auth_callback()`関数を直接呼び出しての認証ロジック確認（正しい資格情報→`User`、誤り→`None`）
- [x] `graph.invoke()`の戻り値の形を簡易グラフで実機検証: **dictを返すが、ネストしたPydanticモデル（`ConversationTurn`/`AgentCallRecord`/`QAEvaluation`）はdictの値としてPydanticインスタンスのまま保持される**（`result["agent_calls"][0].agent`のように属性アクセスする。`["agent"]`ではない）。2ターン目に新規`AgentState`インスタンスを渡しても`conversation_history`(reducer付き)が正しく累積されることも確認済み
- ✅ **ブラウザでのE2E動作確認済み（2026-08-23、ユーザー確認）**: ログイン→複数回のメッセージ送信→応答表示まで一連の動作が成功。`cl.make_async`によるsync/asyncブリッジ、Manager→エージェント→QA→最終応答というグラフ実行がChainlitの非同期ハンドラ内で正しく動くことを実地確認
- ✅ **スレッドresume後のライブ表示・リフレッシュ耐性を実機確認済み（2026-08-26、ユーザー確認）**: `docker/chainlit_schema.sql`のカラム不足バグ（2.11節参照）を修正後、resumeしたスレッドで送った質問の回答がライブ表示され、リフレッシュしても消えないことを確認
- ⚠️ **未確認**: CostGuard警告バナーの表示、Langfuseでのtrace/sessionグルーピング（2.10節）
- ⚠️ **開発環境上の注意**: 実装中、`.env`の`APP_PASSWORD`/`POSTGRES_PASSWORD`が別スレッド（同時進行中のセッション）によって書き換えられたと見られる事象が発生した。値そのものは正しく機能している（Postgresコンテナ・アプリとも現在の値で一致）が、複数スレッドが同一`.env`を同時編集する運用には注意が必要

### 4.4 未実装
- [ ] `tests/test_agents.py`
- ✅ **LM Studio疎通確認済み（2026-08-23）**: `.env`の`LM_STUDIO_BASE_URL`は`http://172.26.160.1:12345/v1`（ポートを12345に変更）、`LM_STUDIO_MODEL`は`google/gemma-4-26b-a4b`（LM Studioが実際に返すモデルIDと一致させるため`gemma-4-26b-a4b`から修正）。6エージェント全てで`response_format`+JSON Schemaによる構造化出力の疎通を確認。**切り分けメモ**: 当初`172.26.160.1:1234`宛にタイムアウトしていたが、Windows側から`localhost`では応答するのに`172.26.160.1`（WSL用仮想アダプタのIP）では応答しない状態だったため、ファイアウォールではなく**LM Studio側のサーバーが`127.0.0.1`のみにバインドされ、ローカルネットワークに公開されていなかったこと**が原因と特定。LM Studioの「ローカルネットワークへの公開」設定を有効化して解消（6節に詳細追記）
- ✅ **Anthropicクレジット残高問題は解消済み（2026-08-23）**: `claude-haiku-4-5`で疎通確認、`fallback_node`（`claude-sonnet-5`）でも実際に応答生成・コスト記録（CostGuard累計`$0.004826`）まで確認済み
- ⚠️ **`tools/maps.py`は実API未検証**: Serper検索APIクォータを消費しないよう、serper.pyでの疎通確認で設計の妥当性を代表確認するに留めた
- ⚠️ **Manager主導ループ（2.8節）: 単一エージェント委任経路とQAフィードバックループは実LM Studioで確認済みだが、異なる専門エージェント間の実際のリレー（researcher→nutritionist等）は未観測**（4.2節参照。コード上は正しく配線されておりモックでは確認済みなので、機能欠陥ではなくローカルモデルの計画傾向の問題。より複合的なクエリでの追加観察が必要）
- ✅ **ブラウザでのE2E動作確認済み**（4.3節参照）: ログイン→メッセージ送信→Manager〜QA〜応答表示。スレッド履歴の一覧・再開は未確認

### 4.5 現在のディレクトリツリー

```text
local-agent-mesh/
├── .env                       # ✅ 全シークレット設定済み。複数スレッドで同時編集中のため注意（4.3節）
├── .env.example               # ✅ シークレット・環境固有値のテンプレート
├── .gitignore                 # ✅ .chainlit/, .files/, postgres_dataも追加済み
├── README.md                  # ✅ Chainlit起動手順に更新済み
├── docker-compose.yml          # ✅ PostgreSQL（Chainlitスレッド履歴用）。起動・スキーマ自動作成確認済み
├── pyproject.toml             # ✅ Python 3.13 / uv / 依存関係定義。[project.scripts]は削除済み(CLI廃止)
├── uv.lock                    # ✅
├── config/
│   └── default.yaml           # ✅ 調整パラメータ（モデル名、CostGuard閾値、キャッシュTTL、manager.max_loops）
├── data/
│   └── .gitkeep                # ✅ SQLite格納用（DBファイル自体は.gitignore対象）
├── docker/
│   └── chainlit_schema.sql     # ✅ Chainlit公式データレイヤー用スキーマ（chainlit-communityから取得、PostgreSQL専用）
├── docs/
│   ├── initial_plan.md        # ✅ 初期案（経緯記録として残置）
│   └── dev_plan.md            # ✅ 本ドキュメント
├── src/
│   ├── __init__.py            # ✅
│   ├── app.py                  # ✅ Chainlitアプリ本体（旧main.pyを置き換え）
│   ├── config.py               # ✅ .env + config/*.yaml統合、起動時バリデーション、Postgres/Chainlit認証設定込み
│   ├── state.py                 # ✅ AgentState / QAEvaluation / ConversationTurn / AgentCallRecord(2.8節)
│   ├── graph.py                  # ✅ StateGraph配線（全ノード実装済み）
│   ├── telemetry.py               # ✅ Langfuse計測・CostGuard・traced_query(2.10節)
│   ├── persistence.py             # ✅ checkpointer(msgpack許可リスト設定込み)・query_history・search_cacheテーブル
│   ├── prompts.py                  # ✅ プロンプトインジェクション対策・コンテキスト最適化
│   ├── llm_client.py                # ✅ LM Studio共有ヘルパー（response_format構造化出力）
│   ├── context.py                    # ✅ AppContext（各種クライアントの共有コンテナ）
│   ├── agents/
│   │   ├── __init__.py         # ✅
│   │   ├── manager.py            # ✅ 分類+マルチエージェント協調ループ+manager_finalize（2.8節、実LM Studio疎通確認済み）
│   │   ├── researcher.py        # ✅ Web調査（LM Studio+Serper、LM Studio側は実LLM疎通確認済み）
│   │   ├── analyst.py           # ✅ 純粋推論（LM Studio、実LLM疎通確認済み）
│   │   ├── nutritionist.py      # ✅ レシピ生成+NGキーワードガードレール（実LLM疎通確認済み）
│   │   ├── map_agent.py         # ✅ 場所検索（LM Studio+Serper Places、LM Studio側は実LLM疎通確認済み）
│   │   └── qa.py                 # ✅ QA評価・Fallback・Degraded（実LLM/実Claude疎通確認済み）
│   └── tools/
│       ├── __init__.py         # ✅
│       ├── serper.py            # ✅ Serper Web検索クライアント。実APIで疎通確認済み
│       ├── maps.py              # ✅ Serper Placesクライアント（実API未検証）
│       └── cache.py             # ✅ SearchCache（SQLite、provider+query+paramsキー）
└── tests/
    ├── __init__.py             # ✅
    └── test_agents.py           # 未実装
```

---

## 5. 実装順序（ロードマップ）

### Phase 1: 開発環境 & 基盤セットアップ
- [x] `pyproject.toml` の作成
- [x] `.env.example` / `config/default.yaml` の作成
- [x] `config.py`: `.env` + `config/default.yaml` 統合読み込みロジックの実装
- [x] Langfuse 初期化ラッパー（`init_telemetry`/`traced_call`）の実装

### Phase 2: 各エージェント & ツールの実装
- [x] `tools/serper.py`: Serper API クライアント（tenacityによるリトライ、Langfuse Span連携、`prompts.wrap_external_content`でスニペットをラップ）。5xx/接続エラーのみリトライし4xxはリトライしない設計。実APIで疎通確認済み
- [x] `tools/maps.py`: Serper Places / Maps クライアント（serper.pyと同様の設計を踏襲）
- [x] `tools/cache.py`: SQLiteベースの検索結果キャッシュ（`search_cache`テーブルは`persistence.py`で作成済み）
- [x] `agents/router.py`: ルーティング判定 + 毎ターンの一時フィールドリセット契約（`graph.py`のrouter_nodeドキストリング参照）
- [x] `agents/researcher.py`, `agents/analyst.py`, `agents/nutritionist.py`, `agents/map_agent.py`
- [x] `agents/qa.py`: 構造化チェック方式の自己評価ロジック（`state.QAEvaluation`を使用）& Claude Fallback/Degraded実行部
- [x] `telemetry.py`: CostGuard（コスト累積管理・ハードブロック判定）の実装

### Phase 3: LangGraph ステートマシンの統合
- [x] `state.py`: エージェント間で引き渡す `AgentState` Pydantic モデル定義（`conversation_history`含む）
- [x] `graph.py`: StateGraph の構築（Router -> 各Agent -> QA -> (finalize | CostGuard -> Fallback/Degraded -> finalize) -> End）。ノード本体はPhase 2でスタブ解消
- [x] `persistence.py`: SqliteSaver checkpointer と `query_history` ログの実装
- [x] コンテキスト長最適化（`prompts.recent_context`で直近ターンを切り詰め）

### Phase 4: 動作検証 & UI（Chainlit。CLIは不採用、2.9節）
- [x] `docker-compose.yml` + `docker/chainlit_schema.sql`: PostgreSQL起動・スキーマ自動作成確認済み
- [x] `telemetry.py`: `traced_query`（Langfuseのクエリ単位trace/session grouping、2.10節）
- [x] `persistence.py`: checkpointerのmsgpack許可リスト設定（将来のブロック警告に対処）
- [x] `src/app.py`: Chainlitアプリ本体（認証、データ永続化、`on_chat_start`/`on_chat_resume`/`on_message`）
- [x] ブラウザでのE2E動作確認（ログイン→メッセージ送信→応答）。スレッド履歴の一覧・再開は未確認
- [ ] テスト実行（レシピ検索、ローカル検索、業務分析クエリでのLangfuseダッシュボード計測確認。1クエリ=1traceになっているか）
- [ ] コスト上限到達シナリオの動作確認（ハードブロックが正しく機能し、警告文がChainlit上に表示されるか）

---

## 6. 開発環境（ハマった点・回避策）

* `uv 0.12.4` インストール済みを確認。`uv python list` で `cpython-3.13.15-linux-x86_64-gnu` を含む複数のPython 3.13ビルドが利用可能なことを確認済み（`uv sync`時に自動解決される想定）。
* `pyproject.toml` のビルドバックエンドは `hatchling` を採用（`packages = ["src"]`）。
* **`langgraph-checkpoint-sqlite` と `pyyaml` は当初 `pyproject.toml` に未記載だった。** `SqliteSaver`（`langgraph.checkpoint.sqlite`）は`langgraph`本体とは別パッケージ、`pyyaml`は`config/default.yaml`読み込みに必須だが間接依存でしかなく`.venv`に実体がなかった。`uv add langgraph-checkpoint-sqlite pyyaml`で解決（`aiosqlite`, `sqlite-vec`が付随してインストールされる）。
* **Langfuse SDKはv4系（`langfuse==4.14.4`、OTelベース）。** 本ドキュメントで当初参照していたv2系API（`langfuse_context.span()`等）は存在しない。実際は`get_client().start_as_current_observation(name=..., as_type=...)`（コンテキストマネージャ）+ `.update(usage_details=..., cost_details=..., output=...)`、認証確認は`Langfuse(...).auth_check() -> bool`。ライブラリのソース（`inspect.signature`）を直接確認して実装した。
* **LangGraphの`StateGraph`はPydantic `BaseModel`を`state_schema`にそのまま使え、`context_schema`+`Runtime[ContextT]`でノード・条件分岐関数の両方に共有オブジェクト（設定・CostGuard等）を注入できる（`langgraph==1.2.11`で動作確認済み）。** ノード/条件分岐関数の第2引数に`runtime: Runtime[ContextT]`を書くだけで良く、追加の登録は不要。
* **`add_conditional_edges`は`path_map`（第3引数）を渡さないと、`draw_mermaid()`で分岐先が正しく描画されない。** 実行時のルーティング自体はpath_map無しでも動くが、可視化・到達可能性チェックのため、返しうる全ノード名をリストまたはdictで明示的に渡すこと。
* **`AppContext`は`graph.py`ではなく独立した`context.py`に置く。** `graph.py`がagents/*.pyをimportし、agents/*.pyもAppContextの型を必要とするため、`graph.py`内にAppContextを定義すると循環importになる。
* **OpenAI SDK (`openai==3.3.1`) の `client.chat.completions.parse(response_format=<Pydanticモデル>)`** で構造化出力のリクエスト送信・レスポンスのパース・バリデーションまで一括で行える（JSON Schemaを手動生成する必要はない）。`message.parsed`が結果、`message.refusal`が拒否時の理由。
* **Anthropic SDK (`anthropic==1.0.0`)** は `client.messages.create(model=..., max_tokens=..., system=..., thinking={"type": "adaptive"}, messages=[...])`。レスポンスの`usage.input_tokens`/`usage.output_tokens`から実測コストを計算し、`CostGuard.record_cost`に渡す設計にした（Claude側のusage APIで正確な値が取れるため、固定額の見積りは使わない）。
* **（解消済み・2026-08-23）当初サンドボックス環境からLM Studio（WSLホスト`172.26.160.1:1234`）へ接続できずタイムアウトしていた問題。** ローカルLLMを呼ぶ全エージェント（router/researcher/analyst/nutritionist/map_agent/qa）は、一旦モックの`OpenAI`クライアント（`unittest.mock.MagicMock`で`chat.completions.parse`をスタブ）でロジックのみオフライン検証していたが、本セッションでユーザー環境から実LM Studioへの疎通・構造化出力を確認できた。**切り分けの経緯**: ポートを`1234`→`12345`に変更しても同じくタイムアウトし、かつユーザーのWindows端末自身から`http://172.26.160.1:12345`（WSL用仮想アダプタのIP）にアクセスしても応答がない一方`http://localhost:12345`には応答があったため、WSL⇔Windows間のファイアウォールではなく**LM Studioのサーバーが`127.0.0.1`のみにバインドされ「ローカルネットワークへの公開」がOFFだったこと**が原因と特定。当該設定をONにして解消。また`.env`の`LM_STUDIO_MODEL`がLM Studioの返す実際のモデルID（`google/gemma-4-26b-a4b`、`google/`プレフィックスあり）と不一致だったため修正した。同様の症状（WSLからは疎通不可・Windows側でもゲートウェイIP経由だと不可）が今後別のローカルサーバー（他のLLMランタイム等）でも起きうるので、まずWindows側で`localhost` vs ゲートウェイIPの疎通差分を確認する切り分け手順を踏むこと。
* **（解消済み・2026-08-23）Anthropicアカウントのクレジット残高不足。** `fallback_node`はリクエストがAPIに正しく到達し、モデル名`claude-sonnet-5`も受理されたが、`invalid_request_error`（残高不足）で応答は得られなかった。ユーザーがクレジット追加後、`claude-haiku-4-5`での疎通、および`fallback_node`本体（実際の応答生成＋CostGuardへのコスト記録）まで確認済み。
* **オフラインテストで実装漏れを1件発見・修正**: `nutritionist_node`のNGキーワードガードレール（`NutritionistOutput.contains_allergen_warning`）が計算されるだけで戻り値のdictに反映されておらず、ユーザーに一切届かない状態だった。回答冒頭に警告文を付与するよう修正済み（agents/nutritionist.py参照）。
* **検証スクリプトで`init_telemetry(settings)`を呼ばずに`structured_completion`（内部で`traced_call`→Langfuseのグローバルクライアントを使用）を呼ぶと、「Langfuse client initialized without public_key」という警告が出る。** これはコード側の不具合ではなく、Langfuseのグローバルクライアントは`init_telemetry()`実行時に初めてキー付きで登録される設計のため。アプリ本体（`src/app.py`）では起動時に`init_telemetry()`を呼ぶため問題にならないが、アドホックな検証スクリプトを書く際は呼び忘れに注意する。
* **Chainlit公式`SQLAlchemyDataLayer`はSQLite非対応（実質PostgreSQL専用）。** 詳細は2.11節。`pip install chainlit-sqlalchemy[sqlite]`という情報はPyPIに存在しないパッケージで、コミュニティ由来の不正確な情報だった。データレイヤー機能自体はChainlit本体に同梱されているが動作には別途`sqlalchemy`が必要、かつスキーマが`UUID`/`JSONB`/`TEXT[]`というPostgres専用型を使っている。「ドキュメント上SQLite対応と書かれている」ことを鵜呑みにせず、パッケージの実在確認・スキーマの実際の型・クエリコードのドライバ依存箇所を実機で確認してから採否を決めるべき、という教訓
* **LangGraphの`JsonPlusSerializer`はデフォルトで未登録のカスタム型（Pydanticモデル等）を「警告付きで全て許可」する。** `LANGGRAPH_STRICT_MSGPACK=true`にすると将来デフォルトでブロックされる。`SqliteSaver(conn, serde=JsonPlusSerializer(allowed_msgpack_modules=[...]))`で使用する型を明示的に許可リスト化しておくと安全（`persistence.py`参照）。
* **docker-composeの`.env`読み込みは`$`をシェル変数展開のように解釈する。** `CHAINLIT_AUTH_SECRET`にランダム生成された`$`を含む文字列が入っていたため、`docker compose up`実行時に`The "I" variable is not set`という警告が出た（実害はない。docker-compose.yml側で`${I}`のような形でその値を参照していないため）。今後.env内の値がdocker-compose側の変数展開ロジックと衝突しないか、`$`を含む生成シークレットを扱う際は留意する。
* **`graph.invoke()`は必ずdictを返すが、`AgentState`内のネストしたPydanticモデル（`ConversationTurn`/`AgentCallRecord`/`QAEvaluation`）は再帰的にdict化されず、Pydanticインスタンスのまま値として残る。** `result["agent_calls"][0].agent`のように属性アクセスする必要があり、`result["agent_calls"][0]["agent"]`ではない(以前の設計メモの誤りをここで訂正)。
* **（解消済み・2026-08-26）`docker/chainlit_schema.sql`の`steps`テーブルが`chainlit==2.11.1`の実装と食い違い、全メッセージのPostgres永続化がサイレントに失敗していた。** 詳細・調査経緯は2.11節。この種のスキーマ不整合はChainlit側で例外を再送出せず`logger.warning`止まりにする設計のため、アプリはクラッシュせず「起動ログにエラーが出ていない」ように見えてしまう。Chainlitのデータレイヤー関連で違和感のある挙動（履歴が反映されない等）が出た場合は、まずWARNINGログも含めてターミナル出力を確認すること。

---

## 7. 次のセッションで最初にやること

1. ✅ ~~ブラウザでのE2E動作確認（ログイン→メッセージ送信→応答）~~ 完了（2026-08-23、ユーザー確認）
2. ✅ ~~スレッドresumeでのフォローアップ質問の応答表示~~ 完了（2026-08-26、ユーザー確認。`docker/chainlit_schema.sql`のカラム不足バグ修正込み、2.11節参照）。以下が残タスク
3. Langfuse上で1クエリ＝1つのtrace（`session_id`=`thread_id`でグルーピング）にまとまっていることを確認する（2.10節）
4. `tests/test_agents.py`: これまでオフラインで書いた手動検証スクリプトをpytestのテストとして正式化する（モックLM Studioクライアントのフィクスチャ化。Manager単体ループの4シナリオ含む）
5. `tools/maps.py`（Serper Places）は実API未検証のまま。Serperクォータに余裕があるタイミングで疎通確認を行う
6. Manager主導ループが実際に**異なる専門エージェント間でリレーする**ケース（4.4節の既知の挙動参照）をより誘発しやすいクエリで観察する。必要であれば`_LOOP_SYSTEM_PROMPT`（`agents/manager.py`）の文言調整も検討する
7. `config/default.yaml`の`cost_guard.hard_limit_usd`を一時的に下げる等でハードブロックを誘発し、Chainlit上に警告文が表示されることを確認する
