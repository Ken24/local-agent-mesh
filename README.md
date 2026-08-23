# local-agent-mesh

ローカルLLM（LM Studio）を中核としたマルチエージェント検索・分析システム。Gemini等クラウドAIのWeb検索不具合時のバックアップとして動作し、回答品質が低い場合のみClaudeへフォールバックする。

詳細な設計・ロードマップは [docs/dev_plan.md](docs/dev_plan.md) を参照。

## セットアップ

```bash
uv sync
cp .env.example .env  # APIキー・LM Studioエンドポイント等、環境固有値を設定
```

モデル名やコスト上限などコード変更なしに調整したいパラメータは `config/default.yaml` を編集する（シークレットは含めないこと）。

## 前提

- LM Studioが起動しており、`.env`の`LM_STUDIO_BASE_URL`で指定したエンドポイントで推論可能なこと
- Serper APIキー、Anthropic APIキーを取得済みであること
