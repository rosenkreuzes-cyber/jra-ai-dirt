"""Patch the already validated stage12 watcher image, not the original 171 image."""
import ast
import re
from pathlib import Path


def patch(source):
    s = source.replace("\r\n", "\n")
    def sub(old, new):
        nonlocal s
        if s.count(old) != 1:
            raise ValueError("watch anchor mismatch: " + old[:120])
        s = s.replace(old, new)
    tree = ast.parse(s)
    functions = {x.name: x for x in tree.body if isinstance(x, ast.FunctionDef)}
    for name, argc in (("basic", 2), ("signature", 1)):
        n = functions[name]
        if len(n.args.args) != argc or n.args.vararg or n.args.kwarg or n.decorator_list:
            raise ValueError("unreviewed watcher signature: " + name)
        pattern = r"(?m)^def " + name + r"\("
        if len(re.findall(pattern, s)) != 1:
            raise ValueError("watch function not unique: " + name)
        s = re.sub(pattern, "def _base_" + name + "(", s)
    sub("   other=dict(ranking=ranking,top4=four,bets=bets,bet_unit=unit)",
        """   other=dict(ranking=ranking,top4=four,bets=bets,bet_unit=unit)
   from wager_policy import course_extra_fields,verify_course_extra
   verify_course_extra(p,card,r)
   if 'course_extra_enabled' in p:
    other.update(course_extra_fields(card,ranking,bets,unit,r,p['course_extra_enabled']))""")
    sub("  hit=any(set(b)==set(res['top3']) for b in p.get('bets',list(itertools.combinations(p['top4'],3))))\n  if confirmed_hit(p,res)!=hit or paid!=(res['trio_payout_100yen']*p.get('bet_unit',100)//100 if hit else 0):flag('的中払戻相違',i)",
        """  base_hit=any(set(b)==set(res['top3']) for b in p.get('bets',list(itertools.combinations(p['top4'],3))))
  extra=p.get('extra_bet')
  extra_hit=bool(extra and set(extra['horses'])==set(res['top3']))
  hit=base_hit or extra_hit
  expected_paid=res['trio_payout_100yen']*((p.get('bet_unit',100) if base_hit else 0)+(extra['stake'] if extra_hit else 0))//100
  if confirmed_hit(p,res)!=hit or paid!=expected_paid:flag('的中払戻相違',i)""")
    sub("def main():", """def basic(i,r):
 from wager_policy import verify_course_extra
 p=r.get('prediction')
 if p:
  verify_course_extra(p,r['card'],r)
  # The old basic audit validates the unchanged base ticket format.
  base=dict(p)
  if 'course_extra_enabled' in p:
   base['stake']=p['bet_unit']*len(p['bets'])
  base.pop('extra_bet',None)
  base.pop('course_extra_enabled',None)
  r=dict(r,prediction=base)
 return _base_basic(i,r)

def signature(p):
 import json
 base=_base_signature(p)
 # Also compare separately stored ticket, enabled state and total stake,
 # deriving legacy stake only for the monitor's reconstructed base dict.
 stake=p.get('stake',p.get('bet_unit',100)*len(p.get('bets',[])))
 return (base,json.dumps(p.get('extra_bet'),sort_keys=True),
         p.get('course_extra_enabled'),stake)

def main():""")
    compile(s, "watch171.py", "exec")
    return s


if __name__ == "__main__":
    p=Path("/app/watch171.py")
    p.write_text(patch(p.read_text(encoding="utf-8")),encoding="utf-8")
    print("COURSE_EXTRA_WATCH_PATCH_OK",flush=True)
