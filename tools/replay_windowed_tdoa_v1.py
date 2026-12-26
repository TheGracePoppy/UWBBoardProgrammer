"""Compare bounded TDoA windows on a local recording; no BLE, UART or cloud."""
import argparse
from collections import Counter
import json
from pathlib import Path
import statistics
import sys
import time

ROOT=Path(__file__).resolve().parents[1]
sys.path[:0]=[str(ROOT/'app/revisions/v20'),str(ROOT/'app/battery_calibration/v2'),str(ROOT/'app/ble_prototype/v1')]
from uwb_board_programmer.recording import replay


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--input',type=Path,required=True)
    parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--durations',type=float,nargs='+',default=[2.,3.,4.])
    parser.add_argument('--step',type=float,default=1.)
    parser.add_argument('--lookahead',type=float,default=1.)
    args=parser.parse_args()
    if args.output.exists():raise FileExistsError(args.output)
    original=Counter();recorded_rejections=Counter()
    with args.input.open(encoding='utf-8') as source:
        for line in source:
            row=json.loads(line);original[row['kind']]+=1
            if row['kind']=='rejected':recorded_rejections[row['data']['reason']]+=1
    reports=[]
    for duration in args.durations:
        windows=[];fixes=[];errors=[]
        def record(kind,value):
            if kind=='window_closed':windows.append(value)
        began=time.perf_counter()
        state=replay(args.input,fixes.append,errors.append,engine='windowed_tdoa_v1',
                     window_settings=dict(window_duration_s=duration,window_step_s=args.step,
                                          lookahead_s=args.lookahead,
                                          buffer_retention_s=max(10.,duration+3.)),record=record)
        reports.append(dict(window_duration_s=duration,window_step_s=args.step,lookahead_s=args.lookahead,
                            wall_seconds=round(time.perf_counter()-began,3),windows_closed=len(windows),
                            accepted_solutions=len(fixes),statuses=dict(Counter(v['solution_status'] for v in windows)),
                            reasons=dict(Counter(v.get('reason_code','accepted') for v in windows)),
                            parse_errors=errors,solver_attempts=state['solver_attempts']))
    output=dict(recorded_baseline=dict(event_counts=dict(original),rejections=dict(recorded_rejections)),
                windows=reports,cloud_connections=0,radio_commands=0,
                note='Recorded baseline is historical engine output, not a replay benchmark. No ground truth is available in this recording.')
    args.output.parent.mkdir(parents=True,exist_ok=True)
    with args.output.open('x',encoding='utf-8') as out:json.dump(output,out,indent=2)
    print(json.dumps({'output':str(args.output),'windows':reports},indent=2))


if __name__=='__main__':main()
