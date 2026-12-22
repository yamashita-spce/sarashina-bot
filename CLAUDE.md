# CLAUDE.md

## プロジェクト概要
Discord の指定チャンネルの投稿に、国産LLM Sarashina (SB Intuitions) の Chat Completions API で回答する Bot。Python + discord.py。

仕組みの全体像（データの流れ・API の役割）は `docs/ARCHITECTURE.md`。**仕組みを変えたらこの文書も更新すること。**

## 構成
- `bot/main.py` — discord.py Client。`on_message` で対象チャンネル/スレッドを判定し、文脈・履歴を組み立てて回答。起動時 `cleanup_leftover_thinking` で残骸を片付ける
- `bot/sarashina.py` — aiohttp ベースの API クライアント `SarashinaClient`（`chat` / `chat_stream`, `model=` で呼び分け。思考モデルには `reasoning_effort` と思考分のトークン上乗せを自動で付ける）と、予約制の `RateLimiter`（モデルごとに独立。`reserve()` が送信可能時刻を返し、`chat(slot=...)` でその時刻に送る）
- `bot/context.py` — `ContextManager`。チャンネル/スレッドごとに「要約＋最終取り込みメッセージID＋直近の生発言」をメモリ保持し、質問時に新着分だけを nano で差分要約 → `build_context_block` でシステムプロンプトに付加。Bot のステータス行（スピナーで始まる）は除外
- `bot/thinking.py` — 思考プロンプト（初回/見直し/回答設計）、`ThinkingView`（思考メモの保持と、段階 `PHASES`・スピナー・進捗バーのステータス描画）、`Animator`（バックグラウンドタスクで `STREAM_EDIT_INTERVAL` ごとにステータスを再描画）、`ThrottledEditor`
- `bot/search.py` — `Searcher`。`route()`(nano で検索判定＋条件抽出, JSON mode) → `search()`(embedding ベクトル検索＋LIKE キーワード検索 → rerank → nano 関連判定で会話と中心発言を選ぶ。期間指定で0件なら期間なしで再検索) → `format_locate()`(リンク付き一覧) / `summarize()`(mini で要約、`[n]` を jump_url リンクに変換)。`allowed_channels()` で質問者が見えるチャンネルに限定
- `bot/search_index.py` — `SearchIndex`(SQLite: messages/chunks/channel_state。チャンクは保存時は embedding=NULL、後で `set_embedding`。ベクトルは 256 次元に切り詰め正規化し numpy 行列でメモリ保持) と `Indexer`(3つのタスク: `_crawl_loop`=取りこぼし補完 `catch_up`＋過去ログ `backfill`（新しいチャンネル順・1年まで）、`_flush_loop`=`on_message` で受けた新着を会話が3分途切れたら保存、`_embed_loop`=未処理チャンクを新しい順にベクトル化（`wait_for_headroom(20)`）)
- `bot/reminder.py` — 返信忘れのリマインド。`Reminder.on_message` がメンション/全体呼びかけを `ReminderStore`(data/reminders.db) に記録 → `_loop` が `REMINDER_CHECK_INTERVAL` ごとに期限切れを `check()`（`message_unit` で前後の連投をまとめる → 返信マーク/スレッド/リアクションで規則判定 → リンク・メンションだけなら不要 → nano `JUDGE_PROMPT` で needs_reply/answered）→ 未返信の相手だけメンションして元発言に返信
- 設定はすべてルートの `.env`（`.env.example` 参照）

## on_message の流れ
ステータス行で返信し Animator 開始 → `searcher.route()` で検索判定（検索なら `handle_search` → 結果を新規投稿してステータス削除で終了）→ 文脈要約(nano) →（`THINKING_ENABLED` 時のみ `think()`: 思考→見直し→mini 枠 `reserve()`→回答設計/待機）→ mini 枠を予約し埋まっていれば「⏳ 回答の順番を待っています」表示 → `sarashina.chat(slot=...)` で mini の回答を一括生成（この間ステータスは「✍️ 回答を書いています」）→ Animator 停止 → 回答を**新規メッセージ**で投稿 → ステータスのメッセージを削除

## ユーザー要望・決定事項（最新）
- **返信忘れのリマインドは停止中**（2026/12/22 ユーザー要望: うるさい）: 本番の `.env` で `REMINDER_ENABLED=false`。コードと data/reminders.db は残してあり、true に戻して再起動すれば再開
- **返信忘れのリマインド**（ユーザー要望: メンションで質問・全体に呼びかけて1日返信が無ければ、その人にメンションしてリマインド）: 元の発言への返信で、末尾に検索・RAG の参考一覧と同じ形（`-# 該当する発言` + `[1] #ch 日時 名前「本文」[→ 移動]`）で元の発言へのリンクを付けて（ユーザー要望）、返信していない相手だけにメンション。全体呼びかけは全員へのメンションはしない。1回だけ・深夜は送らない・72時間超は送らない
  - 文面（ユーザー要望: 面白みが欲しい→「質問の中身がしゃべる」擬人化＋お笑い。その後「ノリ強め・下ネタ弱め」に路線変更: 大げさな感情（闇落ち・ストライキ・家出）＋ダジャレ＋ツッコミ、色っぽい表現は使わない）。JSON が崩れたら1回やり直す: さらに路線変更して現在は「Bot = Discord チャンネルを擬人化したもの。チャットが送られるほど作業量が増えて大変」という設定で、チャンネルが未返信の相手にぼやく（`VOICE_PROMPT` に経過時間・その後のチャット数を渡す。署名 `-# ── #チャンネル より`。関係者の名前を書いてしまう候補は弾く。英字ハンドル＋さん（例「makko さん」）も `VOICE_NG` で弾く）。実際の質問10件で試し、4文字以上の言い回しが3回以上重なることは無かった（ネタの使い回しなし）。nano では例文の丸写し・intro の使い回し・JSON 崩れが多く面白くなかったので **mini** を使う（リマインドは1日数件なので 6 RPM でも問題ない）。1回で候補3つ＋best を出させる。`VOICE_NG`（露骨な単語・URL・メンション）や長さで弾き、ダメなら定型文
  - **大人しめに変更**（ユーザー指摘: 催促通知がうるさい・トーンも）: 3日で3件送り、同じ人に同じ話題で40分差の2通・「そうなんすか？」への送信があった → 疑問符で質問扱いにする上書きを廃止し `JUDGE_PROMPT` を「迷ったら false・相づちの疑問文は false」に、同じ相手へは `REMINDER_COOLDOWN_HOURS`(72) に1回（`ReminderStore.recently_reminded`, `reminded_at` 列）。文面は落ち着いた口調・控えめなユーモア1つ・50字程度。例文の言い回し（「棚の奥にそっと」等）を丸写しするので、決まった言い回しを使わず件の中身から見立てを作るよう指示
  - **ギャグセン高めに**（ユーザー要望）: `VOICE_PROMPT` を技法別（実況/言葉遊び/勘違いボケ/あるある/自由）に5候補、別呼び出しの `PICK_PROMPT` で「意味が通じるか→笑えるか」を審査（作った本人の best は意味不明なボケを推すことがある）。セリフ作りは `reasoning_effort=high`（`REMINDER_VOICE_EFFORT`, `SarashinaClient.chat(reasoning_effort=)` で呼び出しごとに指定可）。「スケールをデカく」と指示したら10件中9件が宇宙・銀河・タイムトラベル落ちになったので、その手の誇張は禁止。モデルが候補に「勘違い:」と技法名を付けることがあるので除去。high は思考が長く JSON が空で返ることがあったので上限を広めに
  - **「お前何言ってんの？」口調に変更**（ユーザー要望: まじでお前何言ってんの？みたいな返答に）: タメ口で心底あきれたツッコミ（「は？」「いやいや」「まじで」「お前」）。ツッコむのは返信していないことだけ・暴言/人格否定/下ネタ禁止は継続。最初は10件中7件が「は？〜、まだ返してないの？」の型になったので、型にはめず書き出しを毎回変え、件の中身へのツッコミ一発で未返信だと伝えるよう指示 → 重なりは「してんの」程度に
  - （以前）**腹たつ口調に変更**（ユーザー要望: いっそ腹たつ感じに）: 頻度の絞り込み（厳しめ判定・72時間クールダウン）はそのまま、文面だけ嫌味・皮肉・煽り（丁寧語で上から目線）に。いじるのは返信していないことだけで、人格・見た目の悪口・暴言・下ネタは禁止（`VOICE_NG` に暴言語も追加）。カタカナ名＋さん（例「マサナオさん」）が出たので `VOICE_NG` で弾く。「その間に◯件も…」をプロンプト例に入れたら10件中5件が同じ言い回しになったので、経過時間・チャット数は数字自体がネタになる時だけ使わせる
  - 実データで検証した設計判断: 多くのメンションは「リンク共有＋`@名前`」の見てね型で、単独の発言だけ見ると誤検知が多い（42件中11件が誤検知）→ 同じ人が前後5分に続けて書いた発言をまとめて判定、リンク・メンションだけは不要、共有・報告は不要とプロンプトで明示。nano は疑問文を「不要」にしがちなので、URL を除いて疑問符があれば質問とみなす。返信マークは同じまとまりの別の発言に付くこともあるので、まとまり全体で見る。改善後は42件中1件（実際の返信漏れ）だけがリマインド対象
- **速さより回答の質を優先**（レート制限を考慮しつつ遅くなってもよい）→ 思考 on、`check_and_revise`（nano が「まず自分で解いて比較」→重大な問題だけ mini が1回書き直す）
- **thinking の UX はパーソナライズ**: `make_plan`（nano, `PLAN_LABELS_PROMPT`）で質問ごとに4段階（gather/think/verify/write）の具体的ラベルを作り、`ThinkingView` が質問者名・topic・段階の進み具合・見つかった会話のメモ（`note()`）と一緒に表示。フェーズ→段階の対応は `PHASE_STAGE`
- mini の枠待ちは `wait_for_mini()` に集約（予約→待機）。待つ間は `view.thinking_labels()` の質問に合わせた思考ラベルを `cycle` で切り替えて表示（ユーザー要望: 待たせている間も thinking を見せる）
- **検索は何往復もして、十分な情報が集まってから出す**（ユーザー要望: 「答えられません」で終わらせない）: `Searcher._deep_search` が nano (`NEXT_QUERY_PROMPT`) で十分か判定→次の検索語、新規が出なくなったら条件を広げる（期間→チャンネル→人）、まとめは mini 枠を先に `reserve()` して `deadline` まで検索を続ける。一致が無ければ `Hit.approx` を立て、呼び出し側で聞き直しにする
- **出力の形をそろえる**（ユーザー要望）: 検索・RAG は「文章で答え＋末尾に参考にした発言」（`Searcher.compose` / `cite()`。本文は短い [n]、リンクは末尾）、何気ない会話は普通の会話文、根拠が足りない時だけ `Searcher.clarify` で聞き直す。根拠なし判定は「元の話題語がどの本文にも無い」(`_deep_search`) か「compose の1文目が見当たらない旨」(`NOT_FOUND`)
- **聞き直しは最終手段**（ユーザー要望: 簡単に聞き直さない・極力一発で答える）: `handle_search` は 通常検索→`compose_answer` → 答えられなければ `search(exhaustive=True)`（5往復固定・十分判定で止めない・条件を広げ切る・根拠語が無くても関連会話で答える）→`compose_answer` → それでもダメなら `clarify`。「十分」は nano 判定＋根拠語が本文にあること
- **回答の精査**（ユーザー要望: 見つかったらすぐ答える癖をやめ、より良い答えか精査）: `Searcher.compose` が mini `chat_many(n=3)` で回答案を複数生成 → nano (`JUDGE_PROMPT`) が根拠・網羅性で審査して選択、`ComposeResult.missing/search` を返す → `handle_search` が欠けている観点を追加検索し、新規会話があれば `compose_answer(refine=True)` で書き直す（1回）。採用は「根拠と食い違う案を除き、回答度最大」（審査員の推しが僅差なら優先）
- **回答度** = `SarashinaClient.answer_scores`: rerank `GENERAL_QA` のスコアを logit にしたもの。生スコアは 0.9999 に張り付くので logit 必須。「質問への答えになっているか」は測れる（答えている 13〜21 / 一部 10〜14 / 答えていない 2〜5）が、事実の正誤は測れない。ユーザー方針「正確さより質問への回答になっているかを見る」。普通の質問でも `check_and_revise` で回答度 < `ANSWER_MIN_SCORE`(7) なら書き直し
- **質問の背景は必ず Discord の会話**（ユーザー要望・最重要）: 既定のシステムプロンプト冒頭に明記。検索の回答 (`Searcher.compose(background=...)`) にもチャンネルの直前の会話を渡す。RAG の `KNOWLEDGE_PROMPT` も「サーバー内で話題なら積極的に選ぶ」
- **「詳しく」「複数」「全て」「N件」で収集量を増やす**（ユーザー要望）: `read_scope()`（nano の detail/breadth/count ＋手がかり語、多い方）→ `SearchRequest.budget`（`Budget.for_request`: 使う会話数・往復数・候補保持数・関連判定数・文脈文字数・回答トークン・1人あたり上限・書き方）。普通の質問でも RAG 件数と回答トークンに反映
- **最終出力の再検査**（ユーザー指摘: 参照リンクのバグ）: `bot/output_check.py`。会話履歴の過去回答は `strip_references`、モデル生出力は `clean_model_output`（モデルが書いた参考一覧・Discord リンクは捏造なので必ず除去、引用番号の連続は3つまで、繰り返し暴走の除去）、検索回答は `verify_citations`（nano が文ごとに裏付けを判定）→ `cite()`（発言 ID で重複統合、一覧に無い番号は本文からも除去）。参考一覧・リンクはシステムだけが付ける
- **検索中の表示は一言コメントを10秒に1回まで**（ユーザー要望:「1回目:」のような表示はダサい）: `ThinkingView.comment()` が `COMMENT_SECONDS` で間引く。待機中の思考ラベルも10秒ごと
- Bot と会話するチャンネルは索引しない（`Indexer.exclude_ids`、起動時に `purge_channel`）。依頼文が検索結果・次の検索語を汚染したため

## ユーザー要望・決定事項（以前）
- 回答はストリーミングせず一気に出す。ステータス（思考ブロック）に上書きせず新規メッセージで投稿する
- Discord には思考の中身を出さず、ステータス（スピナー＋見出し＋進捗バー）だけ表示。Embed は使わない
- 回答後チャンネルには回答だけを残す（ログを重くしない）
- mini の 6 RPM を思考で消費しない（mini 自身に思考させる inline 方式は廃止済み）
- 思考フェーズは既定 off（A/B 検証で mini 単体 9/10 vs 思考あり 10/10 と差が小さく、ユーザー判断で一旦なし）。`THINKING_ENABLED=true` で復活
- サーバーのログは `logs/bot.log`（TimedRotatingFileHandler, 日次, `LOG_RETENTION_DAYS` 日保持）。TTY が無い(systemd)時はコンソール出力しないので journal に溜まらない

## 回答品質の設計判断（実際の不具合から）
- 直近の会話を要約だけで渡すと流れを取り違える（「こうゆうところ」を誤解、過去の話題=釣りを無関係な回答に持ち出す）→ `ContextManager.recent_turns` で直近12件を生の会話ターンとして渡し、要約は「関係する場合だけ使う背景」に格下げ
- mini はシステムプロンプトの文体指示を守りにくい → 最後のユーザー発言に `ANSWER_REMINDER` を付け、`strip_stock_openers` で決まり文句の書き出しを除去
- 検索の振り分けに会話の流れを渡さないと、追加の依頼（「古すぎる」「直近のを」）を解釈できず、プロンプト例の人名をそのまま使ってしまった → 直前6件を渡し、例は匿名化
- Bot への感想が検索扱いになった → `SEARCH_CUES` を含まない投稿は nano を呼ばず chat。order=recent の持ち越しや勝手な until 設定はコード側で補正
- 新しさの重みを日数の半減期で計算すると、会話がまばらなサーバーでは効かない → 結果内の相対順位で評価（関連度 6 : 新しさ 4）

## RAG（普通の質問）
- `Searcher.related()`: embedding 候補15 → rerank 上位6 → nano (`KNOWLEDGE_PROMPT`) で役立つものだけ（最大3）→ `knowledge_block` で `[参N]` 付きでシステムプロンプトへ → `link_knowledge` で `[参N]` をリンク化し末尾に出典
- Sarashina API にマネージドな検索（File Search / Vector Store 相当）は無い。部品の組み合わせで RAG を作る方針（ユーザー要望）
- 天気など最新情報を RAG の無関係なリンクから捏造した例があった → URL だけの発言は根拠にしない＋「最新情報は推測しない」をシステムプロンプトに追加

## 検索の偏り対策（ユーザー指摘: 古すぎる・特定の人に偏る）
- 取り込みは保存とベクトル化を分離（保存は API 不要で全チャンネル約2分、ベクトル化は新しい順に約40件/分）
- 期間指定なしの検索は直近1年 → 0件なら全期間。1人あたり2件まで（`_diversify`）
- 英字キーワードは単語境界で照合（`keyword_pattern`）。nano が落とした候補はクエリ語句そのものを含む場合だけ復活

## 検索の設計判断
- 埋め込みは発言単位ではなく会話チャンク単位（短い発言は意味が取りにくい・埋め込み 60 RPM で全履歴は重い）
- rerank のスコアは無関係でも 0.9 超になることがあり、しきい値に使えない → nano で関連判定（実データで確認済み）
- 実データは URL・画像・相づちが多く、発言単位の rerank ではリンク先選びが不正確 → nano に会話全体を読ませて中心の発言を選ばせる
- `numpy` を使用（requirements.txt）

## Discord の罠
- 連続編集すると最終編集（特に `embed=None` による削除）が後から元に戻ることがある → 回答は編集ではなく新規投稿＋ステータス削除で出す
- ステータスの編集は Animator だけが行う。削除前に必ず `animator.stop()` する
- メッセージ編集は 1.2 秒間隔程度に抑える（Discord のレート制限）

## 開発環境
- システムに pip/venv が無いため `uv`（~/.local/bin/uv）を使用: `uv venv .venv && uv pip install -p .venv -r requirements.txt`
- 本番稼働: systemd ユーザーサービス `sarashina-bot`（`sarashina-bot.service` を ~/.config/systemd/user にシンボリックリンク、linger 有効）
  - 操作: `systemctl --user {status,restart,stop,disable --now} sarashina-bot` / ログ: `tail -f logs/bot.log`
  - Claude Code のシェルから操作する時は `export XDG_RUNTIME_DIR=/run/user/$(id -u)` が必要
- 手動起動: `./run.sh`（サービス稼働中に実行すると二重応答になるので注意）

## Sarashina API の注意点
- エンドポイント: `POST https://api.sarashina.ai/v1/chat/completions`（Bearer 認証）
- OpenAI とほぼ同形式だが、**ドキュメントに無いフィールドは 400**（`max_tokens` は不可 → `max_completion_tokens` を使う。`logprobs`, `stream_options` も不可）
- `max_completion_tokens` の上限は 8000
- **`sarashina3-mini` は 2026/12 に提供終了**（`is not allowed for model` の 400）。後継は思考モデル `sarashina3.2-mini-thinking`（30 RPM, `reasoning_effort` = low/medium/high, `max_completion_tokens` 上限 32768）。思考のトークンも上限に含まれ、小さい上限だと思考途中で切れるので `_payload` が `THINKING_HEADROOM`(4000) を上乗せ（呼び出し側の上限は回答の長さのつもりのまま）。`SARASHINA_REASONING_EFFORT` 既定 low
- レート制限: mini-thinking/translate/asr = 30 RPM、nano/embedding/rerank = 60 RPM、guard/tts = 6 RPM。429 に `Retry-After`（秒）が付くようになったので従う
- 応答の `message.reasoning` は暗号化された思考データ（使っていない）。mini の方が nano より明確に賢い
- `GET /v1/models` は 404
- `<think>` タグは API 側で除去される（思考を区切りたい時は別の見出しを使う）
- `stream: true` は OpenAI 互換の SSE（`data: {...choices[0].delta.content}` / `data: [DONE]`）。`chat_stream` で対応済みだが現在 Bot では未使用
