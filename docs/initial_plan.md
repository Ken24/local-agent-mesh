
# local-agent-mesh: Project Context Journal: Local Multi-Agent Search & Fallback System

## 1. プロジェクト概要

### 1.1 背景と目的
クラウド型AI（Gemini等）のWeb検索不具合・レート制限時のバックアップソリューションとして、ローカルLLMを中核としたマルチエージェントシステムを構築する。日常的な調査（業務リサーチ、子供向けレシピ、周辺スポット検索など）をローカルLLMで自律処理し、外部APIコール量やトークン消費の実態を一元的に可視化・最適化することを目的とする。

### 1.2 コア要件
* **ローカル推論優先**: LM Studio（Gemma 4 26B A4B / OpenAI互換API）を推論ハブとし、固定費ゼロベースで運用する。
* **専門エージェントによる分業**: 検索、分析、栄養・レシピ、地図、品質保証の5エージェントを協調動作させる。
* **ハイブリッドフォールバック**: 回答品質や信頼度が低い場合のみ、Claude 3.5 Sonnet を呼び出して品質を担保する。
* **フルスタック可視化**: LLMのトークン数に加え、非LLM外部API（Serper, Maps等）の実行回数・推定コストを Langfuse 上で一元追跡する。

---

## 2. 技術スタック & インフラ構成

| レイヤー | 採用技術 / サービス | 用途・選定理由 |
| :--- | :--- | :--- |
| **Language & Env** | Python 3.11+, Poetry / uv | 基本開発環境、型安全な開発 |
| **Local LLM Host** | LM Studio (`http://localhost:1234/v1`) | Gemma 4 26B A4B（OpenAI互換APIエンドポイント） |
| **Orchestration** | LangGraph, Pydantic v2 | 状態管理（StateGraph）、型定義、構造化出力 |
| **Observability** | Langfuse (Docker Compose or Cloud) | トークン追跡、カスタムSpan/コスト算出、トレース可視化 |
| **Search API** | Serper API (Google Search / Places) | 高速・低コスト（$0.001/req）なWeb/位置情報検索 |
| **Fallback LLM** | Anthropic API (Claude 3.5 Sonnet) | QA判定時・高難度クエリの品質保証 |

---

## 3. エージェント設計 & 役割定義

### 3.0 Execution Graph (Mermaid & State Transitions)

```mermaid
graph TD
    START([User Query]) --> Router[Router Agent<br/>LM Studio]
    
    Router -->|route == 'research'| Researcher[Researcher Agent<br/>LM Studio + Serper API]
    Router -->|route == 'analyst'| Analyst[Analyst Agent<br/>LM Studio Pure Inference]
    Router -->|route == 'nutrition'| Nutritionist[Nutritionist Agent<br/>LM Studio + Guardrails]
    Router -->|route == 'map'| MapAgent[Map Agent<br/>LM Studio + Serper Places]
    
    Researcher --> QA[QA & Evaluator Agent<br/>LM Studio Judge]
    Analyst --> QA
    Nutritionist --> QA
    MapAgent --> QA
    
    QA -->|quality_score >= 4| END([Final Response])
    QA -->|quality_score < 4| Fallback[Claude Fallback Node<br/>Claude 3.5 Sonnet]
    
    Fallback --> END
```

---

### 3.1 各サブエージェント仕様

#### 1. Router Agent（分類・計画）
* **Engine**: LM Studio (Gemma 4 26B)
* **役割**: 入力クエリを分析し、実行すべきサブエージェント（単一または複数パイプライン）を決定。Pydanticによる構造化スキーマで次のNodeへ渡す。

#### 2. Researcher Agent（Web調査）
* **Engine**: LM Studio + Serper API
* **役割**: 検索キーワードの最適化生成、Serper API（`/search`）実行、取得スニペットの要約・エビデンス抽出。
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
* **役割**: 地域名・施設種別から場所情報を抽出。個人ユースの低コスト化のため、初期実装はSerper Places（`$0.001/req`）を優先利用。

#### 6. QA Agent & Fallback（品質管理）
* **Engine**: LM Studio 評価 ＋ Anthropic API (Claude 3.5 Sonnet)
* **役割**: 生成回答のハルシネーションチェック、制約充足度を1〜5点で自己評価。
* **ルーティング基準**: スコアが4点未満、または情報矛盾を検知した場合のみ Claude 3.5 Sonnet を呼び出し再生成・補正を行う。

---

## 4. テレメトリ & コストトラッキング設計 (Langfuse)

すべてのエージェント実行・LLM推論・外部HTTPリクエストは Langfuse のトレースツリーに紐づけて記録する。

### コスト・メタデータマッピング

| イベント / 操作 | 記録方法 | トラッキング項目 |
| :--- | :--- | :--- |
| **LM Studio (Gemma 4)** | `@observe(as_type="generation")` | Input/Outputトークン（単価 `$0.00`） |
| **Claude 3.5 Sonnet** | Langfuse Anthropic統合 | トークン数 ＋ Anthropic標準レート自動計算 |
| **Serper API (Search/Places)** | `langfuse_context.span()` | `cost=0.001`, `metadata={"provider": "serper"}` |
| **Google Maps API (使用時)** | `langfuse_context.span()` | `cost=0.017`〜`0.032`, `metadata={"provider": "google_maps"}` |

---

## 5. 実装ロードマップ (Claude Code 向けタスクリスト)

### Phase 1: 開発環境 & 基盤セットアップ
- [ ] `pyproject.toml` の作成（`langgraph`, `langfuse`, `openai`, `anthropic`, `pydantic`, `httpx`）
- [ ] `.env.example` の作成（APIキー、LM Studioエンドポイント設定）
- [ ] Langfuse 初期化ラッパーおよびカスタムSpanユーティリティ（APIコスト記録用）の実装

### Phase 2: 各エージェント & ツールの実装
- [ ] `tools/serper.py`: Serper API クライアント（Langfuse Span連携）
- [ ] `tools/maps.py`: Serper Places / Maps クライアント
- [ ] `agents/nutritionist.py`: 安全制約・レシピ生成プロンプトの実装
- [ ] `agents/analyst.py`: 構造化分析プロンプトの実装
- [ ] `agents/qa.py`: 自己評価ロジック & Claude Sonnet フォールバック実行部

### Phase 3: LangGraph ステートマシンの統合
- [ ] `state.py`: エージェント間で引き渡す `AgentState` Pydantic モデル定義
- [ ] `graph.py`: StateGraph の構築（Router -> 各Agent -> QA -> End/Fallback）
- [ ] コンテキスト長最適化（前段の要約データのみを渡すステート更新処理）

### Phase 4: 動作検証 & CLIインターフェース
- [ ] `main.py`: インタラクティブにクエリを投入できるCLIの実装
- [ ] テスト実行（レシピ検索、ローカル検索、業務分析クエリでのLangfuseダッシュボード計測確認）

---

## 6. プロジェクト初期ディレクトリ構造

```text
local-multi-agent/
├── .env.example
├── README.md
├── pyproject.toml
├── docker-compose.yml       # Langfuse ローカルインスタンス用 (任意)
├── src/
│   ├── __init__.py
│   ├── main.py              # 実行エントリーポイント (CLI)
│   ├── config.py            # 環境変数・設定管理
│   ├── state.py             # LangGraph State定義
│   ├── graph.py             # グラフワークフロー定義
│   ├── telemetry.py         # Langfuse 計測・ラッパー関数
│   ├── agents/
│   │   ├── __init__.py
│   │   ├── router.py
│   │   ├── researcher.py
│   │   ├── analyst.py
│   │   ├── nutritionist.py
│   │   └── qa.py
│   └── tools/
│       ├── __init__.py
│       ├── serper.py
│       └── maps.py
└── tests/
    └── test_agents.py