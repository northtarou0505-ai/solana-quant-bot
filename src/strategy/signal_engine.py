"""
凄腕トレーダーのエントリー・エグジット判断を行う V3.5 自己学習＆レジーム適応型シグナルエンジン。

【実トレード19戦の検証から導入された4大改善】
1. 順張り天井掴み防止（Anti-Exhaustion Filter）：
   - JUP等で発生した「5分足急騰の天井（BB上限張り付き・RSI過熱）での飛び乗り即失速」を防ぐため、
     RSI上限を64.5に厳格化し、BB上限付近での飛び乗りを制限（大口出来高2.0倍以上のみ許可）。
2. ヨコヨコ閑散相場フィルター（Low-Volatility Chop Filter）：
   - ボリンジャーバンド幅(bb_width_pct)が極端に狭い閑散相場でのエントリーをブロックし、6時間タイムストップ微損を防止。
3. 銘柄×戦略の自己学習ペナルティ（Self-Learning History Filter）：
   - 直近のトレード履歴から「特定の銘柄×戦略（例: JUPの順張り）」が2連敗している場合、
     自動的に要求スコアを引き上げて同じ負けパターンの繰り返しを遮断する。
4. 3段階シグナル判定（"BUY": 78点以上即エントリー / "ASK": 62〜77点判断材料付きTelegram伺い / "HOLD": 見送り）。
"""

from dataclasses import dataclass, field
from typing import Any, List, Optional
from config.settings import SETTINGS
from src.data.market_data import MarketSnapshot
from src.strategy.indicators import TechnicalIndicators, compute_all_indicators


@dataclass
class TradeSignal:
    """エントリー判定結果・判断材料（プラス根拠／懸念点）・損切り利確目標。"""
    symbol: str
    mint_address: str
    action: str  # "BUY" (即自動購入), "ASK" (Telegramでユーザー判断を仰ぐ), "HOLD" (待機)
    strategy_name: str
    confidence_score: int  # 0〜100の確信度スコア
    entry_price: float
    stop_loss_price: float
    take_profit_price: float
    stop_loss_pct: float
    take_profit_pct: float
    net_risk_reward_ratio: float
    reason: str
    indicators: TechnicalIndicators
    pros: List[str] = field(default_factory=list)
    cons: List[str] = field(default_factory=list)


class QuantSignalEngine:
    """相場環境（レジーム）と過去の銘柄別勝敗履歴から最適判断を下すV3.5クオンツエンジン。"""

    def _calculate_history_penalty(
        self, symbol: str, strategy_name: str, trade_history: Optional[List[Any]]
    ) -> tuple[int, Optional[str]]:
        """
        過去のトレード履歴を分析し、同じ「銘柄×戦略」で直近連敗している場合は自己学習ペナルティを課す。
        """
        if not trade_history:
            return 0, None

        matching = [
            t for t in trade_history
            if getattr(t, "symbol", "") == symbol and getattr(t, "strategy_name", "") == strategy_name
        ]
        if len(matching) < 2:
            return 0, None

        last_two = matching[-2:]
        if all(getattr(t, "net_pnl_pct", 0.0) < -0.20 for t in last_two):
            losses_count = 0
            for t in reversed(matching):
                if getattr(t, "net_pnl_pct", 0.0) < -0.20:
                    losses_count += 1
                else:
                    break
            penalty = min(16, losses_count * 6)
            msg = (
                f"自己学習警戒: {symbol}×{strategy_name} は直近{losses_count}連敗中のため"
                f"スコアを-{penalty}点厳格化（ダマシ連続回避）"
            )
            return penalty, msg
        return 0, None

    def _evaluate_mexc_factors(
        self, snapshot: MarketSnapshot
    ) -> tuple[int, List[str], List[str]]:
        """
        MEXCの先物資金調達率(Funding Rate)および現物価格とDEX価格の乖離から、
        スコア加減点・プラス材料・懸念材料を抽出する。
        """
        score_delta = 0
        pros: List[str] = []
        cons: List[str] = []

        fr = snapshot.mexc_funding_rate_pct
        spread = snapshot.cex_dex_spread_pct

        # 1. 先物Funding Rate（ロング・ショートの偏り）分析
        if fr <= -0.005:
            score_delta += 6
            pros.append(
                f"MEXC先物で空売り過多 (FR={fr:+.4f}%) → ショートカバー（踏み上げ急反発）の強い追い風"
            )
        elif fr >= 0.030:
            score_delta -= 6
            cons.append(
                f"MEXC先物でロング過熱 (FR={fr:+.4f}%) → ロング清算による急な下ヒゲ反落リスクあり"
            )
        elif fr != 0.0:
            pros.append(f"MEXC先物Funding Rateは中立安定圏 ({fr:+.4f}%) で過熱感なし")

        # 2. MEXC現物 vs Solana DEX の先行価格差（リード・ラグ）分析
        if spread >= 0.18:
            score_delta += 4
            pros.append(
                f"MEXC現物価格がDEXより +{spread:.2f}% 先行して買われており、DEX側の追随上昇期待大"
            )
        elif spread <= -0.22:
            score_delta -= 5
            cons.append(
                f"MEXC現物価格がDEXより {spread:+.2f}% 低く、中央集権取引所(CEX)側で先行売り圧力あり"
            )

        return score_delta, pros, cons

    def evaluate_snapshot(
        self,
        snapshot: MarketSnapshot,
        sol_1h_change_pct: float = 0.0,
        trade_history: Optional[List[Any]] = None,
        sol_htf_trend: str = "HTF_NEUTRAL",
    ) -> TradeSignal:
        """
        市場スナップショット・上位足(1時間足)地合い・SOL相対強度・過去履歴を分析し、
        鉄板の「BUY」、判断を仰ぐ微妙な「ASK」、見送りの「HOLD」を判断材料付きで返す（V5）。
        """
        ind = compute_all_indicators(
            snapshot.candles_5m,
            latest_spot_price=snapshot.price_usd,
            candles_1h=snapshot.candles_1h,
            price_change_24h_pct=snapshot.price_change_24h_pct,
        )
        price = ind.current_price
        regime = ind.market_regime
        htf_trend = ind.htf_trend
        is_bear_day = (htf_trend == "HTF_BEAR") or (sol_htf_trend == "HTF_BEAR")

        # ATR（ボラティリティ）と上位足・5分足レジームに基づいた動的な損切り幅・利確幅の算出（V5）
        # 本物の上昇相場(5分足BULLかつ上位足BULL)のみ +3.8% 以上を狙い、レンジ・調整期は +2.85%〜 で手堅く利確
        fee_pct = SETTINGS.estimated_roundtrip_fee_pct
        raw_sl_pct = max(ind.atr_pct * 2.2, 1.25)
        if regime == "BULL_TREND" and htf_trend == "HTF_BULL":
            stop_loss_pct = min(raw_sl_pct, SETTINGS.max_stop_loss_pct)
            min_tp_target = SETTINGS.min_take_profit_pct
        else:
            stop_loss_pct = min(raw_sl_pct, SETTINGS.range_max_stop_loss_pct)
            min_tp_target = SETTINGS.range_min_take_profit_pct

        # 往復手数料控除後の実質RRが必ず min_risk_reward_ratio (1.6) 以上になる下限TPを算出
        min_tp_for_rr = (stop_loss_pct + fee_pct) * SETTINGS.min_risk_reward_ratio + fee_pct
        take_profit_pct = max(stop_loss_pct * 2.0, min_tp_target, min_tp_for_rr)

        net_profit_pct = max(take_profit_pct - fee_pct, 0.01)
        net_loss_pct = stop_loss_pct + fee_pct
        net_rr = net_profit_pct / net_loss_pct

        stop_loss_price = price * (1.0 - stop_loss_pct / 100.0)
        take_profit_price = price * (1.0 + take_profit_pct / 100.0)

        is_altcoin = snapshot.symbol != "SOL"
        relative_strength_1h = snapshot.price_change_1h_pct - sol_1h_change_pct if is_altcoin else 0.0
        mexc_delta, mexc_pros, mexc_cons = self._evaluate_mexc_factors(snapshot)

        # --- 1. 全体地合い（マーケットレジーム）緊急防衛フィルター ---
        if sol_1h_change_pct <= -4.5:
            return TradeSignal(
                symbol=snapshot.symbol,
                mint_address=snapshot.mint_address,
                action="HOLD",
                strategy_name="Market_Regime_Guard",
                confidence_score=20,
                entry_price=price,
                stop_loss_price=stop_loss_price,
                take_profit_price=take_profit_price,
                stop_loss_pct=stop_loss_pct,
                take_profit_pct=take_profit_pct,
                net_risk_reward_ratio=net_rr,
                reason=f"地合い警戒待機 (SOL 1h変動={sol_1h_change_pct:+.2f}% の急落局面のため新規買い保護)",
                indicators=ind,
                pros=[],
                cons=[f"基軸通貨SOLが直近1時間で {sol_1h_change_pct:+.2f}% 急落しており市場全体がリスクオフ"],
            )

        # --- 2. ヨコヨコ閑散相場（超低ボラティリティ）フィルター ---
        # ボリンジャーバンド幅が 0.75% 未満かつ出来高が2倍未満の時は、値幅が出ずタイムストップ負けになるため見送る
        if ind.bb_width_pct < 0.75 and ind.volume_ratio < 2.0:
            return TradeSignal(
                symbol=snapshot.symbol,
                mint_address=snapshot.mint_address,
                action="HOLD",
                strategy_name="Low_Volatility_Filter",
                confidence_score=30,
                entry_price=price,
                stop_loss_price=stop_loss_price,
                take_profit_price=take_profit_price,
                stop_loss_pct=stop_loss_pct,
                take_profit_pct=take_profit_pct,
                net_risk_reward_ratio=net_rr,
                reason=f"閑散レンジ待機 (BB幅={ind.bb_width_pct:.2f}% と値動きが極小のため塩漬け防止見送り)",
                indicators=ind,
                pros=[],
                cons=[f"ボリンジャーバンド幅が {ind.bb_width_pct:.2f}% と狭く、手数料負け・タイムストップになりやすい閑散相場"],
            )

        # =====================================================================
        # 戦略A: トレンドフォロー＆押し目ブレイクアウト（順張り・V5 上位足ベア防御＋SOL主力集中）
        # =====================================================================
        is_uptrend = (
            ind.ema_9 > ind.ema_21
            and ind.ema_21 >= (ind.ema_50 * 0.998)
            and ind.ema_50_slope_pct >= -0.05
        )
        # V5: 上位足が下落弱気相場(HTF_BEAR)の日は順張り自動BUYを完全禁止（デッドキャットバウンスのダマシ飛び乗り防止）
        # さらにアルトコイン(JUP/BONK等)の順張りは「SOLも対象銘柄も上位足HTF_BULLの本格上昇相場」のみ許可
        htf_allows_trend_buy = (not is_bear_day) and (
            (not is_altcoin) or (htf_trend == "HTF_BULL" and sol_htf_trend == "HTF_BULL")
        )
        rsi_upper_limit = 64.5 if is_altcoin else 67.5
        has_healthy_momentum = 48.0 <= ind.rsi_14 <= rsi_upper_limit
        has_volume_support = ind.volume_ratio >= 1.30
        is_above_fast_ema = price >= ind.ema_9 * 0.998
        max_allowable_extension = ind.ema_9 * (1.0 + max(ind.atr_pct * 2.0, 1.4) / 100.0)
        not_at_bb_ceiling = (price <= ind.bb_upper * 0.998) or (ind.volume_ratio >= 2.0)
        not_overextended = (
            price <= max_allowable_extension
            and ind.close_position_in_range >= 0.55
            and not_at_bb_ceiling
        )
        has_relative_strength = (not is_altcoin) or (relative_strength_1h >= -0.5)

        trend_penalty, trend_penalty_msg = self._calculate_history_penalty(
            snapshot.symbol, "Trend_Breakout_Follow", trade_history
        )

        if (
            htf_allows_trend_buy
            and is_uptrend
            and has_healthy_momentum
            and has_volume_support
            and is_above_fast_ema
            and ind.is_bullish_candle
            and not_overextended
            and has_relative_strength
            and net_rr >= SETTINGS.min_risk_reward_ratio
        ):
            score = 78 - trend_penalty + mexc_delta
            pros = [
                f"上位足【{htf_trend}】×5分足【{regime}】: 長期・短期ともに買い優位のトレンド配列",
                f"RSI(14)が {ind.rsi_14:.1f} と天井過熱前の伸びしろがある推進帯",
                f"出来高が直近平均の {ind.volume_ratio:.2f}倍 に増加し実需買いの裏付けあり",
                f"実質リスクリワード比 1 : {net_rr:.2f} (目標+{take_profit_pct:.1f}% / 損切-{stop_loss_pct:.1f}%)",
            ] + mexc_pros
            cons = list(mexc_cons)
            if trend_penalty_msg:
                cons.append(trend_penalty_msg)
            if is_altcoin:
                pros.append(f"対SOL相対強度(1h)が {relative_strength_1h:+.2f}% と良好")
            if ind.volume_ratio >= 1.8:
                score += 10
            if ind.ema_50_slope_pct >= 0.20:
                score += 6
            if ind.close_position_in_range >= 0.70:
                score += 4
            score = min(score, 98)

            action_type = "BUY" if score >= 78 else "ASK"
            return TradeSignal(
                symbol=snapshot.symbol,
                mint_address=snapshot.mint_address,
                action=action_type,
                strategy_name="Trend_Breakout_Follow",
                confidence_score=score,
                entry_price=price,
                stop_loss_price=stop_loss_price,
                take_profit_price=take_profit_price,
                stop_loss_pct=stop_loss_pct,
                take_profit_pct=take_profit_pct,
                net_risk_reward_ratio=net_rr,
                reason=(
                    f"上昇トレンド順張り合致 ({htf_trend}/{regime}, RSI={ind.rsi_14:.1f}, "
                    f"出来高={ind.volume_ratio:.2f}x, MEXC_FR={snapshot.mexc_funding_rate_pct:+.3f}%, スコア={score})"
                ),
                indicators=ind,
                pros=pros,
                cons=cons,
            )

        # =====================================================================
        # 戦略B: レジーム適応型・急落リバウンド（V5 ベア相場時はSOLの真の大底セリクラのみ厳選）
        # =====================================================================
        not_crashing = snapshot.price_change_24h_pct > -18.0 and snapshot.price_change_1h_pct > -6.0
        has_strong_bounce_wick = (
            ind.is_bullish_candle
            and ind.close_position_in_range >= 0.55
            and ind.is_higher_low_or_reversal
        )

        rev_penalty, rev_penalty_msg = self._calculate_history_penalty(
            snapshot.symbol, "Oversold_Mean_Reversion", trade_history
        )

        if is_bear_day:
            # 弱気下落日(HTF_BEAR): アルトコインは底なし沼リスクのため自動買い禁止。SOLの極限パニック大底セリクラのみ許可
            qualifies_auto_reversion = (
                (not is_altcoin)
                and ind.rsi_14 <= 28.5
                and ind.touched_bb_lower
                and ind.volume_ratio >= 1.50
                and has_strong_bounce_wick
                and not_crashing
            )
        elif regime == "BEAR_DOWNTREND":
            qualifies_auto_reversion = (
                (not is_altcoin)
                and ind.rsi_14 <= 31.0
                and ind.touched_bb_lower
                and ind.volume_ratio >= 1.35
                and has_strong_bounce_wick
                and not_crashing
            )
        else:
            # 上昇・レンジ期：SOLは標準反発で許可、アルトは上位足HTF_BULLまたは強い反発(出来高1.4倍以上)時のみ許可
            alt_ok = (not is_altcoin) or (sol_htf_trend == "HTF_BULL") or (ind.volume_ratio >= 1.40)
            qualifies_auto_reversion = (
                alt_ok
                and (ind.rsi_14 <= 34.0 or (ind.rsi_14 <= 37.5 and ind.touched_bb_lower))
                and ind.volume_ratio >= 1.15
                and has_strong_bounce_wick
                and not_crashing
            )

        if qualifies_auto_reversion and net_rr >= SETTINGS.min_risk_reward_ratio:
            score = 80 - rev_penalty + mexc_delta
            pros = [
                f"相場レジーム【{regime}】に応じた厳格な底打ち条件をクリア (RSI={ind.rsi_14:.1f})",
                f"二番底（安値切り上げ）または包み陽線を確認し、ローソク足上位({ind.close_position_in_range*100:.0f}%)で強く引け",
                f"反発出来高倍率 {ind.volume_ratio:.2f}x により投げ売りの吸収を確認",
                f"実質リスクリワード比 1 : {net_rr:.2f} (目標+{take_profit_pct:.1f}% / 損切-{stop_loss_pct:.1f}%)",
            ] + mexc_pros
            cons = list(mexc_cons)
            if rev_penalty_msg:
                cons.append(rev_penalty_msg)
            if ind.touched_bb_lower:
                score += 6
                pros.append(f"ボリンジャーバンド下限(${ind.bb_lower:.4f})到達からの平均回帰優位性あり")
            if ind.volume_ratio >= 1.6:
                score += 6
            score = min(score, 96)

            action_type = "BUY" if score >= 78 else "ASK"
            return TradeSignal(
                symbol=snapshot.symbol,
                mint_address=snapshot.mint_address,
                action=action_type,
                strategy_name="Oversold_Mean_Reversion",
                confidence_score=score,
                entry_price=price,
                stop_loss_price=stop_loss_price,
                take_profit_price=take_profit_price,
                stop_loss_pct=stop_loss_pct,
                take_profit_pct=take_profit_pct,
                net_risk_reward_ratio=net_rr,
                reason=(
                    f"厳選リバウンド反発合致 (Regime={regime}, RSI={ind.rsi_14:.1f}, "
                    f"二番底陽線, 出来高={ind.volume_ratio:.2f}x, MEXC_FR={snapshot.mexc_funding_rate_pct:+.3f}%, スコア={score})"
                ),
                indicators=ind,
                pros=pros,
                cons=cons,
            )

        # =====================================================================
        # ボーダーライン（微妙な局面：スコア62〜77点）の検出 -> ユーザーに判断を仰ぐ (ASK)
        # ※弱気下落日(is_bear_day)は順張りASKを出さず「休むも相場」を徹底
        # =====================================================================
        if (not is_bear_day) and ind.ema_9 > ind.ema_21 and price >= ind.ema_21 and 46.0 <= ind.rsi_14 <= 72.0:
            pros = [
                f"短期トレンドは上昇配列 (EMA9=${ind.ema_9:.4f} > EMA21=${ind.ema_21:.4f})",
                f"現在価格(${price:.4f})は中期サポートEMA21(${ind.ema_21:.4f})の上方を維持",
                f"実質リスクリワード比 1 : {net_rr:.2f} (目標+{take_profit_pct:.1f}% / 損切-{stop_loss_pct:.1f}%)",
            ] + mexc_pros
            cons = list(mexc_cons)
            score = 66 - (trend_penalty // 2) + mexc_delta
            if trend_penalty_msg:
                cons.append(trend_penalty_msg)
            if is_altcoin and not (htf_trend == "HTF_BULL" and sol_htf_trend == "HTF_BULL"):
                cons.append(f"アルトコイン順張りの安全基準（上位足HTF_BULL確認）が未達（現在: {htf_trend} / SOL:{sol_htf_trend}）")
            if ind.volume_ratio < 1.30:
                cons.append(f"出来高倍率が {ind.volume_ratio:.2f}x と順張り基準(1.30x)より薄く、高値失速・ダマシの懸念あり")
            else:
                pros.append(f"出来高倍率は {ind.volume_ratio:.2f}x と十分")
                score += 4
            if is_altcoin and not has_relative_strength:
                cons.append(f"基軸SOLに対して1時間モメンタムが劣後({relative_strength_1h:+.2f}%)しており出遅れ感あり")
            if ind.ema_50_slope_pct < -0.05:
                cons.append(f"上位足EMA50の傾きがまだ下向き({ind.ema_50_slope_pct:+.2f}%)で戻り売りに押される懸念")
            if ind.rsi_14 > 64.5 or not not_at_bb_ceiling:
                cons.append(f"RSI({ind.rsi_14:.1f})またはBB上限付近まで既に伸びており、天井掴みの警戒が必要")
            if not ind.is_bullish_candle or ind.close_position_in_range < 0.55:
                cons.append("直近足が陰線または上ヒゲが長く、買いの勢いがまだ未確定")

            if cons and score >= 60 and net_rr >= SETTINGS.min_risk_reward_ratio:
                return TradeSignal(
                    symbol=snapshot.symbol,
                    mint_address=snapshot.mint_address,
                    action="ASK",
                    strategy_name="Borderline_Trend_Setup",
                    confidence_score=min(score, 77),
                    entry_price=price,
                    stop_loss_price=stop_loss_price,
                    take_profit_price=take_profit_price,
                    stop_loss_pct=stop_loss_pct,
                    take_profit_pct=take_profit_pct,
                    net_risk_reward_ratio=net_rr,
                    reason=(
                        f"🤔 判断伺い: 上昇基調だが一部懸念あり "
                        f"({htf_trend}/{regime}, RSI={ind.rsi_14:.1f}, Vol={ind.volume_ratio:.2f}x, MEXC_FR={snapshot.mexc_funding_rate_pct:+.3f}%)"
                    ),
                    indicators=ind,
                    pros=pros,
                    cons=cons,
                )

        # 弱気下落日(is_bear_day)の逆張りASKはSOLの極限売られすぎ(RSI<=32)に限定
        allow_dip_ask = (
            ((not is_altcoin) and ind.rsi_14 <= 32.0 and ind.is_bullish_candle)
            if is_bear_day
            else (ind.rsi_14 <= 38.5 or ind.touched_bb_lower)
        )
        if allow_dip_ask and not_crashing:
            pros = [
                f"短期オシレーターは売られすぎ水準に接近 (RSI={ind.rsi_14:.1f}, BB下限=${ind.bb_lower:.4f})",
                f"反発すれば+{take_profit_pct:.1f}%を狙える安値エリア (実質RR 1 : {net_rr:.2f})",
            ] + mexc_pros
            cons = list(mexc_cons)
            score = 65 - (rev_penalty // 2) + mexc_delta
            if rev_penalty_msg:
                cons.append(rev_penalty_msg)
            if is_bear_day or regime == "BEAR_DOWNTREND":
                cons.append(
                    f"現在【下落弱気相場 ({htf_trend}, 24h={snapshot.price_change_24h_pct:+.1f}%)】のため、"
                    f"早仕掛けするとさらに一段掘る（落ちるナイフ）リスクが高い時期"
                )
            if not ind.is_higher_low_or_reversal:
                cons.append("まだ安値を切り下げている最中で、二番底（底固め）が確認できていない")
            if not ind.is_bullish_candle or ind.close_position_in_range < 0.55:
                cons.append("力強い下ヒゲ反発陽線がまだ確定しておらず、売り圧力が残存")
            if ind.volume_ratio < 1.20:
                cons.append(f"出来高倍率が {ind.volume_ratio:.2f}x と少なく、大口の買い支え（セリクラ）が未確認")

            if cons and score >= 60 and net_rr >= SETTINGS.min_risk_reward_ratio:
                return TradeSignal(
                    symbol=snapshot.symbol,
                    mint_address=snapshot.mint_address,
                    action="ASK",
                    strategy_name="Borderline_Dip_Rebound",
                    confidence_score=min(score, 76),
                    entry_price=price,
                    stop_loss_price=stop_loss_price,
                    take_profit_price=take_profit_price,
                    stop_loss_pct=stop_loss_pct,
                    take_profit_pct=take_profit_pct,
                    net_risk_reward_ratio=net_rr,
                    reason=(
                        f"🤔 判断伺い: 安値圏だが{htf_trend}/{regime}のため底打ち見極め局面 "
                        f"(RSI={ind.rsi_14:.1f}, Vol={ind.volume_ratio:.2f}x)"
                    ),
                    indicators=ind,
                    pros=pros,
                    cons=cons,
                )

        if is_bear_day:
            hold_reason = (
                f"🛡️ ベア相場防御待機 [{htf_trend}/24h:{snapshot.price_change_24h_pct:+.1f}%] "
                f"(休むも相場: 順張り禁止 / RSI={ind.rsi_14:.1f})"
            )
        else:
            hold_reason = (
                f"優位性待機中 [{htf_trend}/{regime}] (Price=${price:.4f}, RSI={ind.rsi_14:.1f}, "
                f"Slope={ind.ema_50_slope_pct:+.2f}%, Vol={ind.volume_ratio:.2f}x)"
            )
        return TradeSignal(
            symbol=snapshot.symbol,
            mint_address=snapshot.mint_address,
            action="HOLD",
            strategy_name="None",
            confidence_score=40,
            entry_price=price,
            stop_loss_price=stop_loss_price,
            take_profit_price=take_profit_price,
            stop_loss_pct=stop_loss_pct,
            take_profit_pct=take_profit_pct,
            net_risk_reward_ratio=net_rr,
            reason=hold_reason,
            indicators=ind,
            pros=[],
            cons=["弱気相場防御中、または優位性条件未達の中立レンジ帯"],
        )
