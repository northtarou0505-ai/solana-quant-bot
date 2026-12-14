"""
Jupiter Swap API v1 (lite-api.jup.ag / api.jup.ag) を用いた注文執行モジュール（PAPER仮想売買 ＆ LIVE実資金両対応・V5.2本番完全版）。
1,000円少額実戦運用向けに、以下の安全装置を備える：
- 最新 Jupiter Swap API v1 (APIキー不要の lite-api.jup.ag/swap/v1 対応、JUPITER_API_KEY設定時は api.jup.ag 優先)
- LIVEモード時のオンチェーン実残高取得（ネイティブSOL残高 ＆ SPLトークン実残高 USDC/JUP/BONK）
- ガス代リザーブ絶対保護（SOL購入・売却時に 0.012 SOL を絶対に割り込ませない物理キャップ）
- Priority Fee上限キャップ（50,000 lamports以下 ≒ 約1円以下）によるガス代負け防止
- Publicリポジトリ（GitHub Actions）稼働時のログプライバシー保護（TX署名・ウォレット公開防止）
"""

import base64
import json
import os
import time
from typing import Optional
import requests
from config.settings import SETTINGS, SUPPORTED_TOKENS


def _format_tx_for_log(tx_sig: str) -> str:
    """
    PublicリポジトリのGitHub Actions上で実行されている場合、
    第三者にウォレットアドレスを特定されないよう公開ログ上のトランザクション署名をマスクする。
    """
    if os.getenv("GITHUB_ACTIONS") == "true":
        return f"{tx_sig[:6]}...{tx_sig[-6:]} (Publicログ保護のためマスク済)"
    return f"https://solscan.io/tx/{tx_sig}"


class JupiterSwapExecutor:
    """Jupiter Swap API v1 アグリゲーターを通じたスワップ執行クラス。"""

    def __init__(self, mode: str = SETTINGS.trading_mode):
        """執行モード（PAPER または LIVE）とRPC・Jupiterエンドポイントを初期化する。"""
        self.mode = (mode or "PAPER").strip().upper()
        self.rpc_url = (SETTINGS.solana_rpc_url or "https://api.mainnet-beta.solana.com").strip()
        self.jupiter_api_key = (os.getenv("JUPITER_API_KEY") or "").strip()

        # JUPITER_API_KEYがあれば公式api.jup.ag、なければ無料のlite-api.jup.agを使用
        if self.jupiter_api_key:
            base_jup = "https://api.jup.ag/swap/v1"
        else:
            base_jup = "https://lite-api.jup.ag/swap/v1"

        self.quote_url = f"{base_jup}/quote"
        self.swap_url = f"{base_jup}/swap"

        self.session = requests.Session()
        self.session.headers.update({"Content-Type": "application/json"})

        self.jup_headers: dict[str, str] = {"Accept": "application/json"}
        if self.jupiter_api_key:
            self.jup_headers["x-api-key"] = self.jupiter_api_key

    def _rpc_call(self, method: str, params: list) -> dict:
        """Solana JSON-RPC 2.0 エンドポイントへ直接リクエストを送信する。"""
        payload = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": method,
            "params": params,
        }
        resp = self.session.post(self.rpc_url, json=payload, timeout=12)
        resp.raise_for_status()
        data = resp.json()
        if "error" in data and data["error"]:
            raise RuntimeError(f"Solana RPC error ({method}): {data['error']}")
        return data.get("result", {})

    def _load_keypair(self):
        """環境変数 SOLANA_PRIVATE_KEY からPhantomサブウォレットの秘密鍵を読み込む。"""
        import base58
        from solders.keypair import Keypair

        raw_key = os.getenv("SOLANA_PRIVATE_KEY", "").strip()
        if not raw_key or raw_key == "your_private_key_here":
            raise ValueError(
                "LIVEモードには環境変数 SOLANA_PRIVATE_KEY の設定が必要です。"
                "Phantomの自動売買専用サブアカウントの秘密鍵を Secrets または .env に設定してください。"
            )

        if raw_key.startswith("["):
            secret_bytes = bytes(json.loads(raw_key))
            return Keypair.from_bytes(secret_bytes)
        secret_bytes = base58.b58decode(raw_key)
        return Keypair.from_bytes(secret_bytes)

    def get_wallet_pubkey_str(self) -> str:
        """LIVEモード用ウォレットの公開鍵（アドレス文字列）を返す。"""
        return str(self._load_keypair().pubkey())

    def get_wallet_sol_balance(self) -> float:
        """ウォレット内のネイティブSOL実残高をオンチェーンRPCから取得する。"""
        if self.mode == "PAPER":
            return 0.05
        pubkey = self.get_wallet_pubkey_str()
        result = self._rpc_call("getBalance", [pubkey])
        lamports = int(result.get("value", 0))
        return lamports / (10 ** 9)

    def get_wallet_spl_balance(self, mint_address: str) -> float:
        """
        指定したSPLトークン（USDC, JUP, BONK等）のオンチェーン実残高を取得する。
        トークン口座がまだ存在しない場合は 0.0 を返す。
        """
        if self.mode == "PAPER":
            return 0.0
        pubkey = self.get_wallet_pubkey_str()
        result = self._rpc_call(
            "getTokenAccountsByOwner",
            [
                pubkey,
                {"mint": mint_address},
                {"encoding": "jsonParsed"},
            ],
        )
        accounts = result.get("value") or []
        total_ui = 0.0
        for acc in accounts:
            try:
                token_amount = acc["account"]["data"]["parsed"]["info"]["tokenAmount"]
                ui_amt = token_amount.get("uiAmount")
                if ui_amt is not None:
                    total_ui += float(ui_amt)
            except Exception:
                continue
        return total_ui

    def get_wallet_usdc_balance(self) -> float:
        """ウォレット内の本物のUSDC残高をオンチェーンから取得する。"""
        usdc_mint = SUPPORTED_TOKENS["USDC"].mint_address
        return self.get_wallet_spl_balance(usdc_mint)

    def check_sol_gas_reserve(self) -> tuple[bool, float]:
        """
        ウォレット内のネイティブSOL残高がガス代リザーブ（0.012 SOL）以上あるか確認する。
        """
        sol_balance = self.get_wallet_sol_balance()
        return sol_balance >= SETTINGS.min_sol_gas_reserve, sol_balance

    def run_live_preflight_check(self) -> bool:
        """
        お金を1円も使わずに、LIVE本番稼働に必要な5項目（秘密鍵・SOLガス代・USDC種銭・Jupiter v1疎通）を事前診断する。
        """
        print("\n" + "=" * 68)
        print("🩺 【Solana LIVE本番稼働 プリフライト事前診断】")
        print("-" * 68)
        all_ok = True

        # 1. 秘密鍵＆ウォレットアドレス確認
        try:
            pubkey = self.get_wallet_pubkey_str()
            print(f"  ✅ [1/4] 秘密鍵デコード成功 | アドレス: {pubkey}")
        except Exception as exc:
            print(f"  ❌ [1/4] 秘密鍵エラー: {exc}")
            print("=" * 68)
            return False

        # 2. ネイティブSOL残高（ガス代リザーブ）確認
        try:
            has_gas, sol_bal = self.check_sol_gas_reserve()
            if has_gas:
                print(f"  ✅ [2/4] SOLガス代残高 OK: {sol_bal:.5f} SOL (最低必要: {SETTINGS.min_sol_gas_reserve} SOL)")
            else:
                print(
                    f"  ❌ [2/4] SOLガス代不足: 現在 {sol_bal:.5f} SOL "
                    f"(最低 {SETTINGS.min_sol_gas_reserve} SOL ≒ 約250〜300円分 を送金してください)"
                )
                all_ok = False
        except Exception as exc:
            print(f"  ❌ [2/4] SOL残高取得エラー: {exc}")
            all_ok = False

        # 3. 実USDC残高（トレード種銭）確認
        try:
            usdc_bal = self.get_wallet_usdc_balance()
            if usdc_bal >= 1.50:
                print(f"  ✅ [3/4] USDCトレード残高 OK: ${usdc_bal:.4f} USDC (最小発注: $1.50 USDC)")
            else:
                print(
                    f"  ⚠️ [3/4] USDC残高不足: 現在 ${usdc_bal:.4f} USDC "
                    f"(最低 $1.50 USDC 以上、推奨 $5〜$7 USDC を送金してください)"
                )
                all_ok = False
        except Exception as exc:
            print(f"  ❌ [3/4] USDC残高取得エラー: {exc}")
            all_ok = False

        # 4. Jupiter Swap API v1 疎通テスト（1 USDC -> SOL 見積もり）
        usdc_mint = SUPPORTED_TOKENS["USDC"].mint_address
        sol_mint = SUPPORTED_TOKENS["SOL"].mint_address
        quote = self.get_quote(usdc_mint, sol_mint, 1_000_000)
        if quote and "outAmount" in quote:
            est_sol = int(quote["outAmount"]) / (10 ** 9)
            print(f"  ✅ [4/4] Jupiter v1 API 疎通 OK: $1.00 USDC -> 約 {est_sol:.6f} SOL ({self.quote_url})")
        else:
            print(f"  ❌ [4/4] Jupiter v1 API 疎通失敗 ({self.quote_url})")
            all_ok = False

        print("-" * 68)
        if all_ok:
            print("🎉 全4項目クリア！いつでも LIVE モードで安全に本番稼働できます！")
        else:
            print("⚠️ 上記の ❌ / ⚠️ 項目を解消してから LIVE モードを開始してください。")
        print("=" * 68)
        return all_ok

    def get_quote(self, input_mint: str, output_mint: str, amount_raw: int) -> Optional[dict]:
        """Jupiter Swap API v1 Quoteエンドポイントから最適ルートと想定受取量を取得する。"""
        if amount_raw <= 0:
            return None

        params = {
            "inputMint": input_mint,
            "outputMint": output_mint,
            "amount": str(amount_raw),
            "slippageBps": str(SETTINGS.slippage_bps),
        }
        try:
            resp = requests.get(self.quote_url, params=params, headers=self.jup_headers, timeout=10)
            resp.raise_for_status()
            quote_data = resp.json()
            price_impact_pct = float(quote_data.get("priceImpactPct", 0) or 0) * 100.0
            if price_impact_pct > 1.0:
                print(f"🛑【スリッページ保護】価格影響度({price_impact_pct:.2f}%)が高すぎるため注文を拒否しました。")
                return None
            return quote_data
        except Exception as exc:
            print(f"【Jupiter見積警告】Quote API取得失敗: {exc}")
            return None

    def execute_buy_with_usdc(
        self, target_symbol: str, usdc_amount: float, spot_price_usd: float
    ) -> Optional[float]:
        """
        USDCを使って指定銘柄（SOL, JUP, BONK等）を購入し、獲得したトークン数量を返す。
        """
        usdc_cfg = SUPPORTED_TOKENS["USDC"]
        target_cfg = SUPPORTED_TOKENS[target_symbol]

        if self.mode == "LIVE":
            has_gas, sol_bal = self.check_sol_gas_reserve()
            if not has_gas:
                print(
                    f"🛑【ガス保護停止】SOL残高({sol_bal:.4f} SOL)が安全リザーブ"
                    f"({SETTINGS.min_sol_gas_reserve} SOL)未満のため発注を中止しました。"
                )
                return None

            # オンチェーン実USDC残高を超えないよう安全キャップ
            actual_usdc = self.get_wallet_usdc_balance()
            safe_usdc = min(usdc_amount, actual_usdc * 0.995)
            if safe_usdc < 1.50:
                print(f"🛑【LIVE購入中止】実USDC残高(${actual_usdc:.4f})が最小発注額($1.50)未満です。")
                return None
            usdc_amount = round(safe_usdc, 4)

        amount_raw = int(usdc_amount * (10 ** usdc_cfg.decimals))
        quote = self.get_quote(usdc_cfg.mint_address, target_cfg.mint_address, amount_raw)

        if self.mode == "PAPER":
            if quote and "outAmount" in quote:
                out_raw = int(quote["outAmount"])
                received_tokens = out_raw / (10 ** target_cfg.decimals)
            else:
                effective_usdc = usdc_amount * (1.0 - (SETTINGS.estimated_roundtrip_fee_pct / 200.0))
                received_tokens = effective_usdc / spot_price_usd

            print(
                f"📝【PAPER購入完了】${usdc_amount:.2f} USDC -> "
                f"{received_tokens:.6f} {target_symbol} (@ ${spot_price_usd:.4f})"
            )
            return received_tokens

        # --- LIVEモード（実資金スワップ執行） ---
        if not quote or "outAmount" not in quote:
            print("🛑【LIVE購入中止】Jupiterから有効なQuoteが取得できませんでした。")
            return None

        tx_sig = self._sign_and_send_swap(quote)
        if not tx_sig:
            return None

        out_raw = int(quote["outAmount"])
        received_tokens = out_raw / (10 ** target_cfg.decimals)
        print(
            f"🚀【LIVE購入成功】${usdc_amount:.2f} USDC -> {received_tokens:.6f} {target_symbol} "
            f"| TX: {_format_tx_for_log(tx_sig)}"
        )
        return received_tokens

    def execute_sell_to_usdc(
        self, target_symbol: str, token_amount: float, spot_price_usd: float
    ) -> Optional[float]:
        """
        保有トークンを売却してUSDCに戻し、獲得したUSDC額を返す。
        LIVEモード時は実残高およびSOLガス代リザーブ(0.012 SOL)を厳格に保護する。
        """
        usdc_cfg = SUPPORTED_TOKENS["USDC"]
        target_cfg = SUPPORTED_TOKENS[target_symbol]

        sell_amount = token_amount
        if self.mode == "LIVE":
            if target_symbol == "SOL":
                actual_sol = self.get_wallet_sol_balance()
                max_sellable_sol = max(0.0, actual_sol - SETTINGS.min_sol_gas_reserve)
                sell_amount = min(token_amount, max_sellable_sol)
            else:
                actual_spl = self.get_wallet_spl_balance(target_cfg.mint_address)
                sell_amount = min(token_amount, actual_spl)

            if sell_amount <= 0:
                print(f"🛑【LIVE売却中止】売却可能な {target_symbol} 実残高がありません。")
                return None

        amount_raw = int(sell_amount * (10 ** target_cfg.decimals))
        quote = self.get_quote(target_cfg.mint_address, usdc_cfg.mint_address, amount_raw)

        if self.mode == "PAPER":
            if quote and "outAmount" in quote:
                out_raw = int(quote["outAmount"])
                received_usdc = out_raw / (10 ** usdc_cfg.decimals)
            else:
                gross_usdc = sell_amount * spot_price_usd
                received_usdc = gross_usdc * (1.0 - (SETTINGS.estimated_roundtrip_fee_pct / 200.0))

            print(
                f"📝【PAPER売却完了】{sell_amount:.6f} {target_symbol} -> "
                f"${received_usdc:.4f} USDC (@ ${spot_price_usd:.4f})"
            )
            return received_usdc

        # --- LIVEモード（実資金スワップ執行） ---
        if not quote or "outAmount" not in quote:
            print("🛑【LIVE売却失敗】Jupiterから有効なQuoteが取得できませんでした。")
            return None

        tx_sig = self._sign_and_send_swap(quote)
        if not tx_sig:
            return None

        out_raw = int(quote["outAmount"])
        received_usdc = out_raw / (10 ** usdc_cfg.decimals)
        print(
            f"🚀【LIVE売却成功】{sell_amount:.6f} {target_symbol} -> ${received_usdc:.4f} USDC "
            f"| TX: {_format_tx_for_log(tx_sig)}"
        )
        return received_usdc

    def _sign_and_send_swap(self, quote_response: dict) -> Optional[str]:
        """
        Priority Fee上限を設定してJupiter Swap v1トランザクションを生成し、
        soldersのVersionedTransaction.populate方式で署名・送信・ブロック確定確認を行う。
        """
        try:
            from solders.message import to_bytes_versioned
            from solders.transaction import VersionedTransaction

            keypair = self._load_keypair()
            payload = {
                "userPublicKey": str(keypair.pubkey()),
                "quoteResponse": quote_response,
                "wrapAndUnwrapSol": True,
                "dynamicComputeUnitLimit": True,
                "prioritizationFeeLamports": {
                    "priorityLevelWithMaxLamports": {
                        "maxLamports": SETTINGS.max_priority_fee_lamports,
                        "priorityLevel": "medium",
                    }
                },
            }
            resp = requests.post(self.swap_url, json=payload, headers=self.jup_headers, timeout=12)
            resp.raise_for_status()
            swap_data = resp.json()

            raw_tx_bytes = base64.b64decode(swap_data["swapTransaction"])
            unsigned_tx = VersionedTransaction.from_bytes(raw_tx_bytes)

            msg_bytes = to_bytes_versioned(unsigned_tx.message)
            signature = keypair.sign_message(msg_bytes)
            signed_tx = VersionedTransaction.populate(unsigned_tx.message, [signature])

            encoded_tx = base64.b64encode(bytes(signed_tx)).decode("ascii")
            tx_sig_str = self._rpc_call(
                "sendTransaction",
                [
                    encoded_tx,
                    {
                        "encoding": "base64",
                        "skipPreflight": False,
                        "preflightCommitment": "confirmed",
                    },
                ],
            )
            if not isinstance(tx_sig_str, str) or not tx_sig_str:
                print(f"🛑【送信エラー】不正なトランザクション署名レスポンス: {tx_sig_str}")
                return None

            if not self._wait_for_confirmation(tx_sig_str):
                print("🛑【TX未確定警告】トランザクションがオンチェーンで確定しなかったか失敗しました。")
                return None

            return tx_sig_str
        except Exception as exc:
            print(f"【エラー】トランザクション署名・送信に失敗しました: {exc}")
            return None

    def _wait_for_confirmation(self, tx_sig_str: str, max_wait_sec: int = 25) -> bool:
        """送信したトランザクションがオンチェーンで成功（err == None）したか確認する。"""
        start = time.time()
        while time.time() - start < max_wait_sec:
            try:
                result = self._rpc_call(
                    "getSignatureStatuses",
                    [[tx_sig_str], {"searchTransactionHistory": True}],
                )
                statuses = result.get("value") or []
                if statuses and statuses[0] is not None:
                    st = statuses[0]
                    if st.get("err") is not None:
                        print(f"🛑【オンチェーンエラー】TX失敗: {st.get('err')}")
                        return False
                    conf_status = st.get("confirmationStatus")
                    if conf_status in ("confirmed", "finalized"):
                        return True
            except Exception:
                pass
            time.sleep(2.0)
        return False
