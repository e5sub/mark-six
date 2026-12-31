"""修正香港跨年被误推算的期号（如 2026138 -> 2027001）。

用法：
    python scripts/fix_hk_cross_year_period.py                # 只报告，不改动数据库
    python scripts/fix_hk_cross_year_period.py --apply         # 执行修正
    python scripts/fix_hk_cross_year_period.py --wrong 2026138 --correct 2027001 --apply

说明：
- 代码已修复根因：香港下期期号优先取赛马会官方公布的 next_record.year/no，
  以后每年跨年会自动跟随官方，无需再手工修正。
- 本脚本仅用于修正修复前已写入数据库的错误期号。
- 预测记录会迁移到正确期号；若正确期号下已存在同用户/同策略记录，则删除重复的错误记录。
- 手动投注记录只列出不自动改动，避免误改用户已提交/已结算的投注。
"""

import argparse
import sys

sys.path.insert(0, ".")

from app import app
from models import LotteryDraw, ManualBetRecord, PredictionRecord, db


def main():
    parser = argparse.ArgumentParser(description="修正香港跨年误推算期号")
    parser.add_argument("--wrong", default="2026138", help="错误期号（默认 2026138）")
    parser.add_argument("--correct", default="2027001", help="正确期号（默认 2027001）")
    parser.add_argument("--apply", action="store_true", help="实际写入数据库；默认仅预览")
    args = parser.parse_args()

    wrong, correct = args.wrong.strip(), args.correct.strip()
    with app.app_context():
        if LotteryDraw.query.filter_by(region="hk", draw_id=wrong).first():
            print(f"跳过修正：{wrong} 已存在真实开奖记录，不是误推算期号。")
            return

        preds = PredictionRecord.query.filter_by(region="hk", period=wrong).all()
        bets = ManualBetRecord.query.filter_by(region="hk", period=wrong).all()
        print(f"香港错误期号 {wrong} -> {correct}")
        print(f"预测记录：{len(preds)} 条；手动投注记录：{len(bets)} 条")

        if not args.apply:
            print("当前为预览模式，未修改数据库。确认无误后加 --apply 执行。")
            return

        moved = removed = 0
        for pred in preds:
            existing = PredictionRecord.query.filter_by(
                user_id=pred.user_id,
                region="hk",
                period=correct,
                strategy=pred.strategy,
            ).first()
            if existing and existing.id != pred.id:
                db.session.delete(pred)
                removed += 1
            else:
                pred.period = correct
                moved += 1
        db.session.commit()
        print(f"修正完成：迁移 {moved} 条预测记录，删除重复 {removed} 条。")
        if bets:
            print(f"另有 {len(bets)} 条手动投注记录仍为 {wrong}，请人工核实：")
            for bet in bets[:20]:
                print(f"  id={bet.id} user_id={bet.user_id} created_at={bet.created_at}")


if __name__ == "__main__":
    main()
