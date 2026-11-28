from flag_engine.engine import get_evaluation_result
ctx={"environment":{"key":"env","name":"dev"},
 "features":{"f":{"key":"1","name":"f","enabled":False,"value":None}},
 "segments":{"1":{"key":"1","name":"acme","rules":[{"type":"ALL","conditions":[{"property":"email","operator":"REGEX","value":"@acme\\.com$"}]}],
   "overrides":[{"key":"2","name":"f","enabled":True,"value":None,"priority":0}]}},
 "identity":{"identifier":"bob","traits":{"email":"bob@acme.com"}}}
r=get_evaluation_result(ctx); print("python engine:", r["flags"]["f"]["enabled"], [s["name"] for s in r["segments"]])
