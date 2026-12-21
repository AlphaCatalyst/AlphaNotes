import csv,json,collections
from pathlib import Path
def cat(v):return '飙升' if v>=2 else '升温' if v>=1 else '降温' if v<=-1 else '中性'
import subprocess
def load(sha):
 return json.loads(subprocess.check_output(['git','show',sha+':reports/hog-heat/data/heat-v2.json']))
x,y=load('24c867a47a15b2c5886cc4a86e959f379c78911e'),load('f61eee131db646676d0b18f878d37d33ea8f4ed1')
def comp(e,f):
 s=e['series'];t=f['series']; assert e['entity_id']==f['entity_id'] and s['dates']==t['dates']
 for i,dt in enumerate(s['dates']):
  if dt>'2026-12-15' or s['h'][i] is None or t['h'][i] is None:continue
  assert all(s[k][i]==t[k][i] for k in ['xhs_z','dy_z','em_z','xhs_search','xhs_user','xhs_engage','dy_idx','em_rank','em_pct'])
  sv,tv=s['h'][i],t['h'][i]
  yield ['股票' if e['entity_type']=='stock' else '关键词',e['name'],e['entity_id'],dt,*(s[k][i] for k in ['xhs_z','dy_z','em_z']),sv,tv,round(tv-sv,2),cat(sv),cat(tv),'是' if cat(sv)!=cat(tv) else '否',s['score'][i],t['score'][i],*(s[k][i] for k in ['xhs_search','xhs_user','xhs_engage','dy_idx','em_rank','em_pct'])]
rows=[r for a,b in zip(x['entities'],y['entities']) for r in comp(a,b)]
p=Path('heat-20261218-diff.csv')
with p.open('w',encoding='utf-8-sig',newline='')as file:
 w=csv.writer(file)
 w.writerow(['类型','标的','代码','观察日','两版小红书异常值σ','两版抖音异常值σ','两版东财异常值σ','00点44分版综合σ','09点16分版综合σ','综合σ变化','旧档位','新档位','是否变色','旧分值','新分值','小红书搜索分','小红书用户','小红书互动','抖音指数','东财名次','东财相对名次(小数)'])
 w.writerows(sorted(rows,key=lambda r:(r[12]=='否',-abs(r[9]),r[1],r[3])))

print('可比条数',len(rows),'综合值变化',sum(r[9]!=0 for r in rows),'跨档',sum(r[12]=='是' for r in rows))
print('最大绝对变化',max(abs(r[9]) for r in rows))
print('输出',p)
