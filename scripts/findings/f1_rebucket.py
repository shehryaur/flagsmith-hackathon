from flag_engine.engine import get_evaluation_result
variants=[{"value":"A","weight":50,"priority":1,"key":"A"},{"value":"B","weight":50,"priority":2,"key":"B"}]
def ctx(with_seg, ident, country):
    c={"environment":{"key":"env","name":"prod"},
       "features":{"checkout":{"key":"101","name":"checkout","enabled":True,"value":"A","variants":variants}},
       "identity":{"identifier":ident,"traits":{"country":country}}}
    if with_seg:  # someone adds an EU override with the SAME 50/50 split (e.g. to change enabled/value elsewhere)
        c["segments"]={"7":{"key":"7","name":"eu","rules":[{"type":"ALL","conditions":[{"property":"country","operator":"IN","value":"DE,FR"}]}],
            "overrides":[{"key":"202","name":"checkout","enabled":True,"value":"A","variants":variants,"priority":0}]}}
    return c
moved=flipped=0
for i in range(10000):
    country = "DE" if i%2 else "US"
    a=get_evaluation_result(ctx(False,f"u{i}",country))["flags"]["checkout"]["value"]
    b=get_evaluation_result(ctx(True,f"u{i}",country))["flags"]["checkout"]["value"]
    if country=="DE": moved+=1; flipped+= a!=b
print(f"users moved into the new override: {moved}; variant changed despite identical 50/50 weights: {flipped} ({flipped/moved:.1%})")
