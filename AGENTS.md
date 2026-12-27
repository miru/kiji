# AGENTS.md — kiji

このリポジトリに固有のルールで、ルールの正本。全プロジェクト共通のルールは [AGENTS-miru.md](AGENTS-miru.md) にあり、このファイルを補う。作業の前に両方を読む。

@AGENTS-miru.md

## ルールの優先順位
- このファイルと AGENTS-miru.md が違うときは、このファイルに従う。このファイルに無いことは AGENTS-miru.md に従う
- AGENTS-miru.md の `[ ]` の空欄（概要、構成・コマンド、変更前の確認が必要な箇所、ADR の場所）は、プロジェクトごとに決める項目。このファイルに書いた内容を使い、書いていない項目は無いものとして扱う
- AGENTS-miru.md は編集しない。直すのはユーザーだけ。プロジェクト固有のことはこのファイルに書く

## 概要
- 目的：AI がおすすめを選ぶ、セルフホスト型のニュースリーダー（RSS/Atom）
- 関連文書：説明と設置は [README_ja.md](README_ja.md)、構成と仕様は [docs/SPEC_ja.md](docs/SPEC_ja.md)、変更の記録は [changelog.md](changelog.md)

## 構成・コマンド
- 言語・実行環境：Python 3.11 以上(設置先は 3.14 を想定し、3.14 でも試験を動かす)、FastAPI、SQLite
- 依存関係の導入：`pip install -r requirements.txt pytest`（仮想環境の中で）
- テスト：`python -m pytest`
- 文書の整合チェック：`python tools/check_docs.py`（日英の見出しの並び、リンク、環境変数、版の項目を確かめる。pytest からも動く）

## ブランチ
- 開発は `develop` で行う。作業ブランチは最新の `develop` から切り、プルリクエストの宛先も `develop` にする。GitHub の既定ブランチは `main` なので、作業の前に切り元を、プルリクエストを出すときに宛先を必ず確かめる
- `main` はリリース専用で、常にリリース済みの版を指す。`main` に入れるのは `develop` から `main` へのプルリクエストだけで、ユーザーがリリースを指示したときに出し、マージコミットでマージする（squash や rebase にすると、`develop` と履歴が分かれるため）
- `develop` にも `main` にも直接コミット・プッシュしない
- 設置（デプロイ）は `main` から行う。このリポジトリの開発作業には含めない

## 文書
- README と仕様書は、日本語版と英語版で見出しの並びと表の数をそろえ、両方を直す
