from flag_engine.engine import get_evaluation_result
def m(traits, op, val):
    c={"environment":{"key":"env","name":"p"},"features":{"f":{"key":"1","name":"f","enabled":False,"value":None}},
       "segments":{"1":{"key":"1","name":"s","rules":[{"type":"ALL","conditions":[{"property":"t","operator":op,"value":val}]}],
       "overrides":[{"key":"2","name":"f","enabled":True,"value":None,"priority":0}]}},
       "identity":{"identifier":"u","traits":{"t":traits}}}
    return get_evaluation_result(c)["flags"]["f"]["enabled"]
print('#4 "0012345" REGEX ^00 ->', m("0012345","REGEX","^00"))
print('#4 "0012345" IN "0012345" ->', m("0012345","IN","0012345"))
print('#4 "abc" REGEX ^a ->', m("abc","REGEX","^a"))
print("#5 'US' IN \"['US', 'CA']\" ->", m("US","IN",str(["US","CA"])), "| IN 'US,CA' ->", m("US","IN","US,CA"))
