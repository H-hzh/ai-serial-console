"""Protocol analyzer regression checks."""
from core.protocol_analyzer import analyze_frames

def main():
    fixed=[bytes.fromhex("FE FE 05 01 11 12 34 56") for _ in range(3)]
    result=analyze_frames(fixed)
    assert result["count"]==3
    assert result["common_header"]=="FE FE 05 01 11 12 34 56"
    assert any(x["protocol"]=="FEFE-OTA-like" for x in result["signatures"])
    variable=[bytes.fromhex("AA 03 01 02 03 00"),bytes.fromhex("AA 04 01 02 03 04 00")]
    # offset 1 length field includes payload length; expected total length = field + 3
    result=analyze_frames(variable)
    assert result["count"]==2
    assert result["variable_length"]
    empty=analyze_frames([])
    assert empty["count"]==0
    print("check_protocol_analyzer: PASS")

if __name__=="__main__": main()
