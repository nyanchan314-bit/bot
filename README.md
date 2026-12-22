# プロスピA Vロード 自動代行 Discord Bot

Discord 経由でお客様から引き継ぎコード + パスワードを受け取り、
プロスピA のVロード (日本一) を自動で周回代行する Bot です。

## 特徴

- **ブラウザ・エミュレータ不要** — 直接 KONAMI の API を叩く軽量動作
- **販売パネル付き** — ボタン UI で顧客が商品を選択 → モーダルで引き継ぎ情報入力
- **DM 配信** — 進捗・結果通知は顧客の DM に直接配信
- **顧客はコマンド不要** — DM 内のボタンで状況確認 / 停止が完結
- **新規アカウント発行** — 管理者コマンドでチュートリアル消化済アカウントを発行、引き継ぎコードを DM 配布
- **並列対応** — 複数アカウントを別端末プロファイル (Pixel / Galaxy / Xperia など 31 種) で同時稼動

## インストール

Windows PowerShell:

```powershell
cd "インストール先のパス\プロスピ自動代行BOT"

# Python 仮想環境を作成
python -m venv .venv
.\.venv\Scripts\Activate.ps1

# 依存ライブラリをインストール
pip install -r requirements.txt

# 設定ファイルを用意
copy .env.example .env
notepad .env
# → DISCORD_TOKEN に Discord Bot トークンを貼り付けて保存

# 起動
python bot.py
```

macOS / Linux:

```bash
cd "インストール先のパス/プロスピ自動代行BOT"
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
nano .env   # DISCORD_TOKEN 設定
python bot.py
```

## Discord Bot の準備

1. https://discord.com/developers/applications で新規アプリケーション作成
2. Bot 設定でトークン生成 → `.env` の `DISCORD_TOKEN` に貼る
3. OAuth2 → URL Generator で以下にチェックして招待 URL を生成
   - Scopes: `bot`, `applications.commands`
   - Bot Permissions: `Send Messages`, `Use Slash Commands`
4. 生成された URL を踏んで自サーバーに Bot 招待

## スラッシュコマンド (管理者のみ)

| コマンド | 説明 |
|---|---|
| **/販売パネル** | チャンネルに商品ボタン付き販売パネルを設置 |
| **/新規発行** | 新規プロスピAアカウントを作成 (チュートリアル消化 + 引き継ぎ情報発行まで自動)、情報を管理者本人の DM に送信 |

**顧客はスラッシュコマンドを一切使いません。** 販売パネルのボタン → モーダル入力 → DM で完結します。

## 運用の流れ

1. 管理者が `/販売パネル` でパネル設置
2. 顧客はパネルのボタンから商品選択
3. モーダルで引き継ぎコード (`trans_cd`, 8 文字) + パスワード入力
4. Bot が引き継ぎログインを実行、代行開始
5. 試合ごとの進捗 (勝敗、スタミナ、Vメダル) が顧客の DM に配信
6. 顧客は DM 内の **📊 進捗確認** / **🛑 代行停止** ボタンで操作完結
7. 目標周数達成または停止で終了
8. 完了後、引き継ぎ情報を Bot 側から完全削除

## 商品ラインナップ

| 商品 | 料金 | 所要時間の目安 |
|---|---|---|
| ★1〜★8 各1回 日本一 | 250 円 | 商品1回あたり 2 時間程度 |
| ★M 10周 | 550 円 | 約 20 時間 |
| ★M 20周 | 1,100 円 | 約 40 時間 |
| ★M 30周 | 1,650 円 | 約 60 時間 |
| ★M カスタム周回 | 10周ごと 550 円 | 時間調整可 |
| エナジーあり ★1〜★8 | 250 円 | エナジー消費で高速 |

## ディレクトリ構成

```
プロスピ自動代行BOT/
├ bot.py                 Discord Bot 本体
├ psp_client.py          プロスピA API クライアント
├ vroad_runner.py        Vロード試合ループ
├ account_creator.py     新規アカウント作成フロー
├ storage.py             アカウント情報の暗号化保存
├ config.py              設定・固定値
├ device_profiles.py     端末プロファイル (31 機種)
├ extensions/            拡張機能 (将来用)
├ data/                  実行時データ (accounts.json, log 等)
├ requirements.txt
├ .env.example           環境変数テンプレート
└ README.md
```

## 速度・制約

- **1 周**: 約 2 時間 (日本一 28 勝達成まで)
- **エナジーあり**: 最速 1 時間/周
- **エナジーなし**: 2〜7 時間/周 (スタミナ自然回復待ち)
- **1 日上限**: 80 試合 / 1 セッション 40 試合
- **代行中はご本人のログイン不可**

## 注意事項

- KONAMI の利用規約上、Bot による自動操作は規約違反に該当する可能性があります
- **BAN リスクはお客様負担**です
- 本ソフトウェアの使用は購入者・利用者の自己責任でお願いします
- **サブアカウントでのご利用を強く推奨**します
- 販売者・配布者は BAN や損害について一切の責任を負いません

## ライセンス

購入者本人および購入者のサーバー運用用途に限ります。再配布は禁止します。
