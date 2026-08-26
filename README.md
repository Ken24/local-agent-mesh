# local-agent-mesh

ローカルLLM（LM Studio）を中核としたマルチエージェント検索・分析システム。Gemini等クラウドAIのWeb検索不具合時のバックアップとして動作し、回答品質が低い場合のみClaudeへフォールバックする。インターフェースはChainlit（Webチャット）。

詳細な設計・ロードマップは [docs/dev_plan.md](docs/dev_plan.md) を参照。

## セットアップ

```bash
uv sync
cp .env.example .env  # APIキー・LM Studioエンドポイント等、環境固有値を設定
uv run chainlit create-secret  # 出力されたCHAINLIT_AUTH_SECRETを.envに設定
docker compose up -d  # スレッド履歴用のPostgreSQLを起動
```

モデル名やコスト上限などコード変更なしに調整したいパラメータは `config/default.yaml` を編集する（シークレットは含めないこと）。

## 起動

```bash
uv run chainlit run src/app.py -w
```

同一端末からのみアクセスする場合はバインドアドレスの指定は不要（デフォルトで`localhost`にバインドされる）。他端末（WSLの場合はWindowsホスト等）からもアクセスしたい場合は `--host 0.0.0.0` を指定する。

```bash
uv run chainlit run src/app.py -w --host 0.0.0.0
```

ブラウザで表示されるログイン画面に `.env` の `APP_USERNAME` / `APP_PASSWORD` でログインする。`--host 0.0.0.0`指定時はLAN上の他端末からも到達可能になる点に注意（ログイン認証は必須のため未認証アクセスはできない）。

## 前提

- LM Studioが起動しており、`.env`の`LM_STUDIO_BASE_URL`で指定したエンドポイントで推論可能なこと
- Serper APIキー、Anthropic APIキーを取得済みであること
- Docker（PostgreSQL、Chainlitのスレッド履歴保存用）が利用可能なこと
