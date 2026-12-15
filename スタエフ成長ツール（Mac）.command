#!/bin/bash
# ダブルクリックで「スタエフ成長ツール」の画面を開く（Mac 用）。
# 設定・お試し・本番・進み具合は、開いた画面でぜんぶできる。
cd "$(dirname "$0")"

if [ ! -x ".venv/bin/python" ]; then
  if ! command -v python3 >/dev/null 2>&1 || ! python3 -c "import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)" 2>/dev/null; then
    echo ""
    echo "【準備がいります】Python が使えません。"
    echo "画面に「コマンドライン・デベロッパ・ツール」を入れる案内が出たら「インストール」を押し、"
    echo "終わったら、もう一度このファイルをダブルクリックしてください。"
    echo "（案内が出ないときは https://www.python.org/downloads/ から Python を入れてください）"
    read -r -p "Enter で閉じます"
    exit 1
  fi
  echo "はじめての準備をしています（数分かかります）..."
  python3 -m venv .venv \
    && .venv/bin/pip install -q --upgrade pip \
    && .venv/bin/pip install -q -r requirements.txt \
    && .venv/bin/playwright install chromium
  if [ $? -ne 0 ]; then
    echo ""
    echo "【失敗】準備がうまくいきませんでした。この画面を Claude に見せてください。"
    read -r -p "Enter で閉じます"
    exit 1
  fi
fi

# コメントの下書きに使う Claude の部品（あとから足したので、なければ入れる）
if ! .venv/bin/python -c "import anthropic" 2>/dev/null; then
  echo "コメント下書きの部品を入れています..."
  .venv/bin/pip install -q "anthropic>=0.120,<1"
fi

.venv/bin/python app.py
