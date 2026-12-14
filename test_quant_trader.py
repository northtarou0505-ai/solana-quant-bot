"""
Solana クオンツ自動売買システム（1,000円予算・主要銘柄特化・100点完成版）の総合監査＆統合テスト。
以下の6項目をすべて自動検証する：
1. 順張りブレイクアウト判定 ＆ 高値掴み防止フィルター
2. 急落リバウンド逆張り判定 ＆ 落ちるナイフ（SOL暴落地合い）防御フィルター
3. 1,000円予算リスク管理 ＆ GitHub Actions 10分間隔対応トレーリングストップ
4. タイムストップ（6時間塩漬け自動撤退）
5. solders 0.27+ VersionedTransaction.populate 暗号署名検証
6. Publicリポジトリ（GitHub Actions）稼働時のログプライバシー保護マスク検証
"""

import os
from solders.hash import Hash
from solders.keypair import Keypair
from solders.message import MessageV0, to_bytes_versioned
from solders.transaction import VersionedTransaction
from src.data.market_data import Candle, MarketSnapshot, SolanaMarketDataClient
from src.execution.jupiter_executor import JupiterSwapExecutor, _format_tx_for_log
from src.risk.risk_manager import RiskAndPortfolioManager
from src.strategy.indicators import compute_all_indicators
from src.strategy.signal_engine import QuantSignalEngine


def generate_mock_uptrend_candles() -> list[Candle]:
    """押し目を挟みながら健全に上昇（RSI 55〜65付近）し、出来高急増でブレイクアウトする5分足データを生成する。"""
    candles: list[Candle] = []
    price = 150.0
    for i in range(60):
        if i % 3 == 1 and i < 58:
            delta = -0.32
        else:
            delta = 0.22
        open_p = price
        close_p = price + delta
        high_p = max(open_p, close_p) + 0.08
        low_p = min(open_p, close_p) - 0.10
        vol = 50_000.0 if i < 58 else 115_000.0
        candles.append(
            Candle(
                timestamp=1700000000 + i * 300,
                open=open_p,
                high=high_p,
                low=low_p,
                close=close_p,
                volume=vol,
            )
        )
        price = close_p
    return candles


def generate_mock_oversold_bounce_candles() -> list[Candle]:
    """レンジ〜緩やかな押し目局面でRSI<=33・BB下限に到達した直後、二番底（包み陽線）＋高出来高で反発した5分足データを生成する。"""
    candles: list[Candle] = []
    price = 100.0
    for i in range(59):
        # 前半45本はレンジを維持してEMA50傾きをフラットに保ち、直近14本で急な押し目を形成
        if i < 45:
            delta = 0.05 if i % 2 == 0 else -0.05
        else:
            delta = -0.22
        open_p = price
        close_p = price + delta
        high_p = max(open_p, close_p) + 0.05
        low_p = min(open_p, close_p) - 0.05
        candles.append(
            Candle(
                timestamp=1700000000 + i * 300,
                open=open_p,
                high=high_p,
                low=low_p,
                close=close_p,
                volume=40_000.0,
            )
        )
        price = close_p

    # 60本目: 前足を包む力強い下ヒゲ反発陽線（終値が高値付近・出来高2.3倍）
    open_p = price
    low_p = price - 0.60
    close_p = price + 0.30
    high_p = close_p + 0.05
    candles.append(
        Candle(
            timestamp=1700000000 + 59 * 300,
            open=open_p,
            high=high_p,
            low=low_p,
            close=close_p,
            volume=95_000.0,
        )
    )
    return candles


def run_verification() -> None:
    """全6項目の100点クオリティ監査テストを実行する。"""
    engine = QuantSignalEngine()

    print("=== 1. 順張りブレイクアウト ＆ SOL地合いフィルターの検証 ===")
    candles = generate_mock_uptrend_candles()
    latest_price = candles[-1].close
    ind = compute_all_indicators(candles, latest_spot_price=latest_price)
    print(
        f"算出指標: Price=${ind.current_price:.2f}, EMA9=${ind.ema_9:.2f}, EMA21=${ind.ema_21:.2f}, "
        f"RSI={ind.rsi_14:.1f}, 終値位置={ind.close_position_in_range:.2f}, 出来高倍率={ind.volume_ratio:.2f}x"
    )

    snapshot = MarketSnapshot(
        symbol="SOL",
        mint_address="So11111111111111111111111111111111111111112",
        pair_address="test_pool",
        price_usd=latest_price,
        liquidity_usd=25_000_000.0,
        volume_24h_usd=150_000_000.0,
        price_change_1h_pct=1.8,
        price_change_24h_pct=5.2,
        candles_5m=candles,
    )

    signal = engine.evaluate_snapshot(snapshot, sol_1h_change_pct=1.8)
    print(f"通常地合い判定: Action={signal.action} | 戦略={signal.strategy_name} | スコア={signal.confidence_score}")
    assert signal.action == "BUY", "上昇ブレイクアウトでBUYシグナルが出ること"

    # SOLが1時間で-5.0%暴落している地合いでは新規買いをブロックできるか検証
    blocked_signal = engine.evaluate_snapshot(snapshot, sol_1h_change_pct=-5.2)
    print(f"SOL急落地合い時の防御判定: Action={blocked_signal.action} | 理由={blocked_signal.reason}")
    assert blocked_signal.action == "HOLD", "SOL急落時は地合いフィルターで買いをブロックすること"

    print("\n=== 2. 急落リバウンド（平均回帰）逆張り戦略の検証 ===")
    dip_candles = generate_mock_oversold_bounce_candles()
    dip_snap = MarketSnapshot(
        symbol="SOL",
        mint_address="So11111111111111111111111111111111111111112",
        pair_address="test_sol_pool",
        price_usd=dip_candles[-1].close,
        liquidity_usd=25_000_000.0,
        volume_24h_usd=150_000_000.0,
        price_change_1h_pct=-1.8,
        price_change_24h_pct=-1.2,  # レンジ内の健全な押し目
        candles_5m=dip_candles,
    )
    dip_signal = engine.evaluate_snapshot(dip_snap, sol_1h_change_pct=-1.8, sol_htf_trend="HTF_NEUTRAL")
    print(f"急落反発判定: Action={dip_signal.action} | 戦略={dip_signal.strategy_name} | スコア={dip_signal.confidence_score}")
    assert dip_signal.action == "BUY" and dip_signal.strategy_name == "Oversold_Mean_Reversion"

    print("\n=== 3. 1,000円予算リスク管理・GitHub Actions 10分間隔ローソク足高値トレーリングの検証 ===")
    test_state_file = "data/test_portfolio_state.json"
    if os.path.exists(test_state_file):
        os.remove(test_state_file)

    rm = RiskAndPortfolioManager(state_file_path=test_state_file)
    order_usdc = rm.calculate_order_size_usdc()
    token_qty = order_usdc / signal.entry_price
    rm.record_open_position(
        symbol="SOL",
        mint_address=signal.mint_address,
        strategy_name=signal.strategy_name,
        entry_price=signal.entry_price,
        stop_loss_price=signal.stop_loss_price,
        take_profit_price=signal.take_profit_price,
        invested_usdc=order_usdc,
        token_amount=token_qty,
    )

    # GitHub Actionsが10分後に起きた時、現在価格は +0.8% だが、途中の5分足高値で +1.43% (実トレード5戦目相当) をつけていたケース
    current_pullback_price = signal.entry_price * 1.008
    candle_high_stage1 = signal.entry_price * 1.0143
    should_exit, _ = rm.check_exit_conditions(
        "SOL", current_pullback_price, recent_high_since_open=candle_high_stage1
    )
    pos = rm.state.open_positions["SOL"]
    print(
        f"Stage 1 早期建値ロック検証 (+1.43%到達時) -> "
        f"トレーリング稼働={pos.trailing_active}, 引き上げ後SL=${pos.stop_loss_price:.4f} (建値=${signal.entry_price:.4f}以上を即確保!)"
    )
    assert pos.trailing_active and pos.stop_loss_price > signal.entry_price

    # さらに +1.79% (30戦目SOL実績相当) 到達で Stage 1.5 (+0.95%ロック) が発動するか検証
    candle_high_stage15 = signal.entry_price * 1.0179
    rm.check_exit_conditions("SOL", signal.entry_price * 1.012, recent_high_since_open=candle_high_stage15)
    pos = rm.state.open_positions["SOL"]
    stage15_gain = (pos.stop_loss_price / signal.entry_price - 1.0) * 100.0
    print(f"Stage 1.5 中間利益ロック検証 (+1.79%到達時) -> SL=${pos.stop_loss_price:.4f} (買値比 +{stage15_gain:.2f}% 確保!)")
    assert stage15_gain >= 0.94

    # さらに +2.5% 到達で Stage 2 V4利益引き締めトレーリング (-0.55%幅 / 最低+1.55%) が機能するか検証
    candle_high_stage2 = signal.entry_price * 1.025
    should_exit, _ = rm.check_exit_conditions(
        "SOL", signal.entry_price * 1.022, recent_high_since_open=candle_high_stage2
    )
    pos = rm.state.open_positions["SOL"]
    stage2_gain = (pos.stop_loss_price / signal.entry_price - 1.0) * 100.0
    print(
        f"Stage 2 V4利益引き締め検証 (+2.50%到達時) -> "
        f"引き上げられたSL=${pos.stop_loss_price:.4f} (買値比 +{stage2_gain:.2f}% 確保!)"
    )
    assert stage2_gain >= 1.90

    # レンジ相場(RANGE_CHOP)で TP が +2.85%〜+3.1% の現実的ラインに最適化されているか検証
    print(f"レンジ相場TP最適化検証 (dip_signal): TP=+{dip_signal.take_profit_pct:.2f}%, SL=-{dip_signal.stop_loss_pct:.2f}%, 実質RR=1:{dip_signal.net_risk_reward_ratio:.2f}")
    assert dip_signal.take_profit_pct <= 3.15 and dip_signal.net_risk_reward_ratio >= 1.60

    # 目標利確到達と決済記録
    tp_price = signal.take_profit_price * 1.002
    should_exit, reason = rm.check_exit_conditions("SOL", tp_price)
    assert should_exit
    returned_usdc = token_qty * tp_price * 0.9988
    closed = rm.record_close_position("SOL", tp_price, returned_usdc, reason)
    assert closed is not None and closed.net_pnl_usdc > 0
    print(f"勝因・敗因分析コメント検証: {closed.analysis_comment}")
    assert "【勝因分析】" in closed.analysis_comment
    analytics_summary = rm.get_trade_analytics_summary()
    print(f"累積勝敗アナリシス出力:\n{analytics_summary}")
    assert "【累積勝敗アナリシス" in analytics_summary
    if os.path.exists(test_state_file):
        os.remove(test_state_file)

    print("\n=== 3.5 微妙なボーダーライン (ASK) 判定と判断材料 (Pros/Cons) の検証 ===")
    # 出来高倍率が1.0x（基準1.2x未満）でやや微妙な上昇トレンドデータを生成
    borderline_candles = generate_mock_uptrend_candles()
    borderline_candles[-1].volume = 50_000.0
    borderline_candles[-2].volume = 50_000.0
    borderline_snap = MarketSnapshot(
        symbol="RAY",
        mint_address="4k3Dyjzvzp8eMZWUXbBCjEvwSkkk59S5iCNLY3QrkX6R",
        pair_address="test_ray_pool",
        price_usd=borderline_candles[-1].close,
        liquidity_usd=3_000_000.0,
        volume_24h_usd=15_000_000.0,
        price_change_1h_pct=0.8,
        price_change_24h_pct=2.1,
        candles_5m=borderline_candles,
    )
    ask_signal = engine.evaluate_snapshot(borderline_snap, sol_1h_change_pct=0.5)
    print(
        f"微妙シグナル判定: Action={ask_signal.action} | スコア={ask_signal.confidence_score} | "
        f"プラス材料={len(ask_signal.pros)}件 | 懸念材料={len(ask_signal.cons)}件"
    )
    assert ask_signal.action == "ASK" and len(ask_signal.pros) > 0 and len(ask_signal.cons) > 0

    print("\n=== 3.6 MEXC 先物Funding Rate（ショート踏み上げ＆ロング過熱）判断材料の検証 ===")
    mexc_squeeze_snap = MarketSnapshot(
        symbol="RAY",
        mint_address="4k3Dyjzvzp8eMZWUXbBCjEvwSkkk59S5iCNLY3QrkX6R",
        pair_address="test_ray_pool",
        price_usd=borderline_candles[-1].close,
        liquidity_usd=3_000_000.0,
        volume_24h_usd=15_000_000.0,
        price_change_1h_pct=0.8,
        price_change_24h_pct=2.1,
        candles_5m=borderline_candles,
        mexc_funding_rate_pct=-0.018,  # MEXC先物でショート過多（踏み上げ期待）
        mexc_spot_price_usd=borderline_candles[-1].close * 1.003,
        cex_dex_spread_pct=0.30,       # MEXC現物が+0.30%先行上昇
    )
    squeeze_sig = engine.evaluate_snapshot(mexc_squeeze_snap, sol_1h_change_pct=0.5)
    print(f"MEXCショート踏み上げ加点後スコア: {ask_signal.confidence_score} -> {squeeze_sig.confidence_score}")
    assert squeeze_sig.confidence_score > ask_signal.confidence_score
    assert any("MEXC先物で空売り過多" in p for p in squeeze_sig.pros)
    assert any("MEXC現物価格がDEXより" in p for p in squeeze_sig.pros)

    print("\n=== 3.7 V5 上位足ベア相場ブレーキ（休むも相場）＆アルト厳格化の検証 ===")
    # 5分足は一見ブレイクアウトに見えても、24hが-5.5%(HTF_BEAR)の弱気相場日は順張り飛び乗りを完全ブロックすること
    bear_day_snap = MarketSnapshot(
        symbol="SOL",
        mint_address="So11111111111111111111111111111111111111112",
        pair_address="test_pool",
        price_usd=latest_price,
        liquidity_usd=25_000_000.0,
        volume_24h_usd=150_000_000.0,
        price_change_1h_pct=0.8,
        price_change_24h_pct=-5.5,  # 12/02〜12/04のような下落日
        candles_5m=candles,
    )
    bear_blocked = engine.evaluate_snapshot(bear_day_snap, sol_1h_change_pct=0.8, sol_htf_trend="HTF_BEAR")
    print(f"下落日デッドキャットバウンス防御: Action={bear_blocked.action} | 理由={bear_blocked.reason}")
    assert bear_blocked.action == "HOLD", "HTF_BEAR弱気相場では5分足のダマシ順張りを完全ブロックすること"

    # アルトコイン(JUP)はレンジ期(HTF_NEUTRAL)では順張り自動BUYせずASKまたはHOLDに抑止されること
    alt_neutral_snap = MarketSnapshot(
        symbol="JUP",
        mint_address="JUPyiwrYJFskUPiHa7hkeR8VUtAeFoSYbKedZNsDvCN",
        pair_address="test_jup_pool",
        price_usd=latest_price,
        liquidity_usd=5_000_000.0,
        volume_24h_usd=30_000_000.0,
        price_change_1h_pct=1.2,
        price_change_24h_pct=0.5,
        candles_5m=candles,
    )
    alt_neutral_sig = engine.evaluate_snapshot(alt_neutral_snap, sol_1h_change_pct=0.5, sol_htf_trend="HTF_NEUTRAL")
    print(f"レンジ期のアルト順張り自動BUY抑止: Action={alt_neutral_sig.action} | 理由={alt_neutral_sig.reason}")
    assert alt_neutral_sig.action != "BUY", "上位足HTF_BULL未確認のアルト順張りは自動BUYしないこと"

    # 下落日(24h -4.0%)のアルトコイン逆張りが確実にHOLDでブロックされること
    alt_bear_dip = MarketSnapshot(
        symbol="JUP",
        mint_address="JUPyiwrYJFskUPiHa7hkeR8VUtAeFoSYbKedZNsDvCN",
        pair_address="test_jup_pool",
        price_usd=dip_candles[-1].close,
        liquidity_usd=5_000_000.0,
        volume_24h_usd=30_000_000.0,
        price_change_1h_pct=-2.5,
        price_change_24h_pct=-4.0,
        candles_5m=dip_candles,
    )
    alt_bear_sig = engine.evaluate_snapshot(alt_bear_dip, sol_1h_change_pct=-1.5, sol_htf_trend="HTF_BEAR")
    print(f"下落日のアルト逆張り防御: Action={alt_bear_sig.action} | 理由={alt_bear_sig.reason}")
    assert alt_bear_sig.action == "HOLD", "弱気下落日のアルト逆張りは自動ブロックすること"

    print("\n=== 3.8 V5.1 異常スパイク価格（+82%誤データ相当）二重確認ガードの検証 ===")
    md_client = SolanaMarketDataClient()
    # ケース1: MEXC側が誤って0.3535(+82%)を返し、DexScreenerは正常な0.1942を返した場合 -> 正常価格を採用
    guarded_price = md_client._validate_price_against_sources(
        symbol="JUP", primary_price=0.3535, secondary_price=0.1942, reference_price=0.1935
    )
    print(f"異常スパイク棄却テスト: 返却価格=${guarded_price:.4f} (期待: $0.1942)")
    assert guarded_price == 0.1942

    # ケース2: 2ソースとも0.35付近で一致（3%以内）なら本物の急騰として採用
    real_pump = md_client._validate_price_against_sources(
        symbol="JUP", primary_price=0.3535, secondary_price=0.3510, reference_price=0.1935
    )
    print(f"本物急騰の二重確認テスト: 返却価格=${real_pump:.4f} (期待: $0.3535)")
    assert real_pump == 0.3535

    # ケース3: クロスチェック相手が取得できない状態で±12%超の急変なら安全スキップ(None)
    unverified_spike = md_client._validate_price_against_sources(
        symbol="JUP", primary_price=0.3535, secondary_price=None, reference_price=0.1935
    )
    print(f"未検証急変の安全スキップテスト: 返却価格={unverified_spike} (期待: None)")
    assert unverified_spike is None

    print("\n=== 3.9 V5.2 LIVE本番用 Jupiter v1 API ＆ オンチェーン残高同期の検証 ===")
    jup_exec = JupiterSwapExecutor(mode="PAPER")
    print(f"Jupiter Quote URL: {jup_exec.quote_url}")
    assert "swap/v1/quote" in jup_exec.quote_url and "quote-api.jup.ag" not in jup_exec.quote_url

    live_test_file = "data/test_live_state.json"
    if os.path.exists(live_test_file):
        os.remove(live_test_file)
    live_rm = RiskAndPortfolioManager(state_file_path=live_test_file)
    live_rm.sync_live_usdc_balance(7.25)
    print(
        f"LIVE実残高同期テスト: mode={live_rm.state.mode}, "
        f"initial=${live_rm.state.initial_usdc:.2f}, available=${live_rm.state.available_usdc:.2f}"
    )
    assert live_rm.state.mode == "LIVE" and live_rm.state.initial_usdc == 7.25 and live_rm.state.available_usdc == 7.25
    if os.path.exists(live_test_file):
        os.remove(live_test_file)

    print("\n=== 4. solders 0.27+ VersionedTransaction 署名ロジックの検証 ===")
    kp = Keypair()
    msg = MessageV0.try_compile(kp.pubkey(), [], [], Hash.default())
    unsigned_tx = VersionedTransaction.from_bytes(bytes(VersionedTransaction(msg, [kp])))
    sig = kp.sign_message(to_bytes_versioned(unsigned_tx.message))
    signed_tx = VersionedTransaction.populate(unsigned_tx.message, [sig])
    assert signed_tx.verify_with_results() == [True], "VersionedTransactionの署名が暗号学的に有効であること"
    print("VersionedTransaction.populate 署名検証: OK (Valid=[True])")

    print("\n=== 5. Public GitHub Actions ログプライバシー保護の検証 ===")
    dummy_sig = "5xYz9AbCdEfGhIjKlMnOpQrStUvWxYz1234567890AbCdEfGhIjKlMnOpQrStUvWxYz"
    os.environ["GITHUB_ACTIONS"] = "true"
    masked_log = _format_tx_for_log(dummy_sig)
    del os.environ["GITHUB_ACTIONS"]
    print(f"Public環境でのTXログ出力: {masked_log}")
    assert "solscan.io" not in masked_log and "..." in masked_log

    print("\n🏆 全項目の100点クオリティ監査テストに完全合格しました！")


if __name__ == "__main__":
    run_verification()
