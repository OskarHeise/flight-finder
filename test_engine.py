import unittest
from pathlib import Path
import app
class EngineTests(unittest.TestCase):
 def setUp(self):
  Path('.runtime').mkdir(exist_ok=True)
  self.p=dict(origins=['VCE','VCE'],destinations=['BCN'],start='2026-12-14',end='2026-12-14',min=4,max=4,roundtrip=True,openjaw=False,alternate=False)
 def offer(self,o,d,day,price):
  return dict(kind='oneway',origin=o,destination=d,date=day,return_date='',price=price,airlines=['Test'],stops=0,found_at='2026-11-14T10:00:00Z',url='https://www.google.com/travel/flights',segments=[dict(from_airport=dict(code=o),to_airport=dict(code=d),departure=dict(date=list(map(int,day.split('-'))),time=[10,0]),arrival=dict(date=list(map(int,day.split('-'))),time=[12,0]))])
 def test_dedup_tasks(self):
  p,t=app.plan(self.p);self.assertEqual(len(t),3);self.assertEqual(p['origins'],['VCE'])
 def test_oneway_no_returns(self):
  self.p['roundtrip']=False;self.assertEqual(len(app.plan(self.p)[1]),1)
 def test_invalid_range(self):
  self.p['end']='2026-12-13'
  with self.assertRaises(ValueError):app.plan(self.p)
 def test_invalid_stay(self):
  self.p['min']=5
  with self.assertRaises(ValueError):app.plan(self.p)
 def test_split_sum_and_order(self):
  a=self.offer('VCE','BCN','2026-12-14',20);b=self.offer('BCN','VCE','2026-12-18',55)
  r=app.combine(dict(parameters=self.p,offers=[a,b,a]));self.assertEqual(len(r),1);self.assertEqual(r[0]['price'],75)
 def test_wrong_duration_excluded(self):
  r=app.combine(dict(parameters=self.p,offers=[self.offer('VCE','BCN','2026-12-14',20),self.offer('BCN','VCE','2026-12-20',55)]));self.assertEqual(r,[])
 def test_alternate_airport(self):
  self.p['origins']=['VCE','TSF'];offers=[self.offer('VCE','BCN','2026-12-14',20),self.offer('BCN','TSF','2026-12-18',30)]
  self.assertEqual(app.combine(dict(parameters=self.p,offers=offers)),[])
  self.p['alternate']=True;self.assertEqual(app.combine(dict(parameters=self.p,offers=offers))[0]['price'],50)
 def test_roundtrip_price_not_doubled(self):
  a=self.offer('VCE','BCN','2026-12-14',65);a.update(kind='roundtrip',return_date='2026-12-18')
  self.assertEqual(app.combine(dict(parameters=self.p,offers=[a]))[0]['price'],65)
 def test_cancel_resume(self):
  old=app.DB;app.DB=Path('.runtime/test-searches.sqlite3')
  try:
   j=app.create(self.p);i=j['id'];self.assertEqual(app.action(i,'cancel')['status'],'cancelled');self.assertEqual(app.action(i,'resume')['status'],'running');self.assertEqual(app.load(i)['done'],0)
  finally:app.DB=old
if __name__=='__main__':unittest.main()
