"""Exact Vietnam-local readiness and the documented HNX transfer sessions."""
from datetime import date, datetime, time
from zoneinfo import ZoneInfo

VIETNAM = ZoneInfo("Asia/Ho_Chi_Minh")
# The provider's daily bar remains the trading-session authority; known holidays
# are skipped early. Other holidays also fail the exact-date bar requirement.
KNOWN_HOLIDAYS = {date(2027, 1, 1)}
HNX_TRANSFER_SUSPENSION = {date(2026,12,24), date(2026,12,25)}
# Preserve the 299-stock transfer cohort from the project's dated active HNX
# roster on 2027-01-02. VNX confirmed all 299 moved to HOSE on 28 December.
# Historical eligibility must remain correct after live exchange labels change.
HNX_TRANSFER_COHORT = frozenset("""ADC ALT AMC AME AMV API APS ARM ATS BAB BAX BBS BCC BCF BED BKC BNA BPC
BTS BTW BVS BXH C69 CAG CAN CAP CAR CCR CDN CEO CET CIA CJC CKV CLH CLM
CMC CMS CPC CSC CST CTB CTP CTT CX8 D11 DAD DAE DC2 DHP DHT DIH DL1 DNC
DNP DP3 DS3 DST DTD DTG DTK DVM DXP EBS ECI EID EVS FID GDW GIC GKM GLT
GMA GMX HAD HAT HBS HCC HCT HDA HEV HGM HHC HJS HKT HLC HLD HMH HMR HOM
HTC HUT HVT ICG IDC IDJ IDV INC INN IPA ITQ IVS KDM KHS KKC KMT KSD KSF
KST KSV KTS L14 L18 L40 LAS LBE LCD LDP LHC LIG MAC MAS MBG MBS MCC MCF
MCO MDC MED MEL MIC MKV MST MVB NAG NAP NBC NBP NBW NDN NDX NET NFC NHC
NRC NSH NST NTH NTP NVB OCH ONE PBP PCE PCH PCT PDB PEN PGN PGS PGT PHN
PIA PIC PJC PLC PMB PMC PMP PMS POT PPE PPP PPS PPT PPY PRC PRE PSC PSD
PSE PSI PSW PTD PTI PTS PTX PV2 PVB PVC PVG PVI PVS QHD QST QTC RCL S55
S99 SAF SCG SCI SD5 SD9 SDC SDG SDN SDU SEB SED SFN SGC SGD SGH SHE SHN
SHS SJ1 SJE SLS SMN SMT SPC SRA SSM STC STP SVN SZB TA9 TD6 TDT TET TFC
THB THD THS THT TIG TJC TKU TMB TMC TMX TNG TOT TPP TSB TTC TTH TTL TTT
TV3 TV4 TVC TVD TXM UNI V12 V21 VBC VC1 VC2 VC3 VC6 VC7 VC9 VCC VCM VCS
VDL VE1 VE3 VE4 VFS VGP VGS VHE VHL VIF VIG VIT VLA VMC VMS VNC VNF VNR
VNT VSA VSM VTC VTH VTJ VTV VTZ WCS WSS X20""".split())

def session_status(requested_date: date, now: datetime | None = None) -> str:
    local = now.astimezone(VIETNAM) if now else datetime.now(VIETNAM)
    if requested_date.weekday() >= 5 or requested_date in KNOWN_HOLIDAYS:
        return "NO_NEW_TRADING_SESSION"
    if requested_date > local.date() or (requested_date == local.date() and local.time() < time(16,0)):
        return "NOT_READY"
    return "READY"

def eligible_symbols(rows, requested_date):
    eligible, suspended = [], []
    for row in rows:
        symbol = str(row.get("symbol") or "").upper()
        if not symbol or row.get("id", True) is None:
            continue
        if requested_date in HNX_TRANSFER_SUSPENSION and (symbol in HNX_TRANSFER_COHORT or str(row.get("exchange")).upper() == "HNX"):
            suspended.append(symbol)
        else:
            eligible.append(symbol)
    return eligible, suspended
