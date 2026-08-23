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

---

## 3. 技術スタック & ドメイン固有の前提条件

### 3.0 技術スタック

| レイヤー | 採用技術 / サービス | 用途・選定理由 |
| :--- | :--- | :--- |
| **Language & Env** | Python 3.13, uv | 基本開発環境、型安全な開発、高速な依存解決 |
| **Local LLM Host** | LM Studio (`http://localhost:1234/v1`) | Gemma 4 26B A4B（MoE / OpenAI互換APIエンドポイント） |
| **Orchestration** | LangGraph, Pydantic v2 | 状態管理（StateGraph）、型定義、構造化出力 |
| **Config（シークレット・環境固有値）** | pydantic-settings + `.env` | APIキー・エンドポイント。起動時バリデーション、`SecretStr`で誤ログ防止 |
| **Config（調整パラメータ）** | `config/default.yaml` | Claudeモデル名、CostGuard閾値、キャッシュTTL等。コード変更なしに調整可能にする（2.6節） |
| **Observability** | Langfuse (Docker Compose or Cloud) | トークン追跡、カスタムSpan/コスト算出、トレース可視化 |
| **Search API** | Serper API (Google Search / Places) | 高速・低コスト（$0.001/req）なWeb/位置情報検索 |
| **Fallback LLM** | Anthropic API (Claude) | QA判定時・高難度クエリの品質保証（2.1節） |
| **Retry** | tenacity | Serper/Anthropic API呼び出しの指数バックオフ |
| **Cache / Persistence** | SQLite | 検索・推論結果キャッシュ、会話状態(checkpointer)、実行履歴ログ |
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

### 4.3 未実装
- [ ] `main.py`（CLI実体。現状は`NotImplementedError`のスタブのみ）
- [ ] `tests/test_agents.py`
- ✅ **LM Studio疎通確認済み（2026-08-23）**: `.env`の`LM_STUDIO_BASE_URL`は`http://172.26.160.1:12345/v1`（ポートを12345に変更）、`LM_STUDIO_MODEL`は`google/gemma-4-26b-a4b`（LM Studioが実際に返すモデルIDと一致させるため`gemma-4-26b-a4b`から修正）。6エージェント全てで`response_format`+JSON Schemaによる構造化出力の疎通を確認。**切り分けメモ**: 当初`172.26.160.1:1234`宛にタイムアウトしていたが、Windows側から`localhost`では応答するのに`172.26.160.1`（WSL用仮想アダプタのIP）では応答しない状態だったため、ファイアウォールではなく**LM Studio側のサーバーが`127.0.0.1`のみにバインドされ、ローカルネットワークに公開されていなかったこと**が原因と特定。LM Studioの「ローカルネットワークへの公開」設定を有効化して解消（6節に詳細追記）
- ✅ **Anthropicクレジット残高問題は解消済み（2026-08-23）**: `claude-haiku-4-5`で疎通確認、`fallback_node`（`claude-sonnet-5`）でも実際に応答生成・コスト記録（CostGuard累計`$0.004826`）まで確認済み
- ⚠️ **`tools/maps.py`は実API未検証**: Serper検索APIクォータを消費しないよう、serper.pyでの疎通確認で設計の妥当性を代表確認するに留めた
- ⚠️ **Manager主導ループ（2.8節）: 単一エージェント委任経路とQAフィードバックループは実LM Studioで確認済みだが、異なる専門エージェント間の実際のリレー（researcher→nutritionist等）は未観測**（4.2節参照。コード上は正しく配線されておりモックでは確認済みなので、機能欠陥ではなくローカルモデルの計画傾向の問題。より複合的なクエリでの追加観察が必要）

### 4.4 現在のディレクトリツリー

```text
local-agent-mesh/
├── .env                       # ✅ ユーザー作成済み。設定読み込み・Langfuse認証チェックとも確認済み
├── .env.example               # ✅ シークレット・環境固有値のテンプレート
├── .gitignore                 # ✅
├── README.md                  # ✅ セットアップ手順
├── pyproject.toml             # ✅ Python 3.13 / uv / 依存関係定義（langgraph-checkpoint-sqlite, pyyaml追加済み）
├── uv.lock                    # ✅
├── config/
│   └── default.yaml           # ✅ 調整パラメータ（モデル名、CostGuard閾値、キャッシュTTL）
├── data/
│   └── .gitkeep                # ✅ SQLite格納用（DBファイル自体は.gitignore対象）
├── docs/
│   ├── initial_plan.md        # ✅ 初期案（経緯記録として残置）
│   └── dev_plan.md            # ✅ 本ドキュメント
├── src/
│   ├── __init__.py            # ✅
│   ├── main.py                 # ✅(スタブのみ) CLIエントリーポイント。Phase 4で実装
│   ├── config.py               # ✅ .env + config/*.yaml統合、起動時バリデーション
│   ├── state.py                 # ✅ AgentState / QAEvaluation / ConversationTurn / AgentCallRecord(2.8節)
│   ├── graph.py                  # ✅ StateGraph配線（ノード本体はPhase 2でスタブ解消）
│   ├── telemetry.py               # ✅ Langfuse計測・CostGuard
│   ├── persistence.py             # ✅ checkpointer・query_history・search_cacheテーブル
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

### Phase 4: 動作検証 & CLIインターフェース
- [ ] `main.py`: インタラクティブにクエリを投入できるCLIの実装（`history`/`show`サブコマンド含む）
- [ ] テスト実行（レシピ検索、ローカル検索、業務分析クエリでのLangfuseダッシュボード計測確認）
- [ ] コスト上限到達シナリオの動作確認（ハードブロックが正しく機能するか）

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
* **検証スクリプトで`init_telemetry(settings)`を呼ばずに`structured_completion`（内部で`traced_call`→Langfuseのグローバルクライアントを使用）を呼ぶと、「Langfuse client initialized without public_key」という警告が出る。** これはコード側の不具合ではなく、Langfuseのグローバルクライアントは`init_telemetry()`実行時に初めてキー付きで登録される設計のため。アプリ本体（`main.py`）では起動時に`init_telemetry()`を呼ぶため問題にならないが、アドホックな検証スクリプトを書く際は呼び忘れに注意する。

---

## 7. 次のセッションで最初にやること

1. `main.py`（CLI実体）を実装する。`AppContext`の構築（LM Studio/Serper/Maps/Anthropicクライアントの初期化）、`get_checkpointer`/`get_connection`/`ensure_schema`の呼び出し、`thread_id`発行、`history`/`show`サブコマンドを含む。`QueryHistoryStore.record`の`agents`引数には`state.agent_calls`から抽出したエージェント名リストを渡す（1エージェント固定ではなくなったため）
2. `tests/test_agents.py`: 今回オフラインで書いた手動検証スクリプトをpytestのテストとして正式化する（モックLM Studioクライアントのフィクスチャ化。Manager単体ループの4シナリオ含む）
3. `main.py`実装後、グラフ全体（manager⇄専門エージェントのループ→qa→(finalize|manager_finalize→qa→…|cost_guard_check→fallback/degraded)→END）をエンドツーエンドで一度通し、Langfuseダッシュボード上でトレースが一気通貫で記録されるか確認する
4. `tools/maps.py`（Serper Places）は実API未検証のまま。Serperクォータに余裕があるタイミングで疎通確認を行う
5. Manager主導ループが実際に**異なる専門エージェント間でリレーする**ケース（4.2節の既知の挙動参照）をより誘発しやすいクエリで観察する。必要であれば`_LOOP_SYSTEM_PROMPT`（`agents/manager.py`）の文言調整も検討する
