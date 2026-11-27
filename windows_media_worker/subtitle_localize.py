"""OCR, translate, and frame-track hard subtitles for local video cleanup."""
import json
import subprocess
from pathlib import Path

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont


def _iou(a, b):
    x1, y1 = max(a[0], b[0]), max(a[1], b[1])
    x2, y2 = min(a[2], b[2]), min(a[3], b[3])
    inter = max(0, x2-x1) * max(0, y2-y1)
    area_a = max(1, a[2]-a[0]) * max(1, a[3]-a[1])
    area_b = max(1, b[2]-b[0]) * max(1, b[3]-b[1])
    return inter / max(1, area_a + area_b - inter)


def process_video(source, output, ffmpeg, translate, region=(0, 0, 1, 1),
                  target_language="English", sample_interval=0.35, blur=17,
                  font_file="C:/Windows/Fonts/arial.ttf", preview_seconds=None):
    source, output = Path(source), Path(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    cap = cv2.VideoCapture(str(source))
    if not cap.isOpened():
        raise RuntimeError("无法打开视频进行字幕识别")
    fps = cap.get(cv2.CAP_PROP_FPS) or 25
    width, height = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH)), int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
    total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
    duration = min(total / fps, float(preview_seconds)) if preview_seconds else total / fps
    if not width or not height or not total:
        cap.release()
        raise RuntimeError("视频没有有效帧")
    try:
        from rapidocr_onnxruntime import RapidOCR
        ocr = RapidOCR()
    except Exception as exc:
        cap.release()
        raise RuntimeError("字幕识别组件无法加载；请安装 rapidocr-onnxruntime") from exc

    rx, ry, rw, rh = region
    step = max(1, round(fps * max(0.15, sample_interval)))
    tracks, last = [], {}
    frame_no = 0
    while frame_no < int(duration * fps):
        cap.set(cv2.CAP_PROP_POS_FRAMES, frame_no)
        ok, frame = cap.read()
        if not ok:
            break
        if frame_no % step == 0:
            x0, y0, x1, y1 = int(width*rx), int(height*ry), int(width*(rx+rw)), int(height*(ry+rh))
            result, _ = ocr(frame[y0:y1, x0:x1])
            now = {}
            for item in result or []:
                poly, text, score = item
                text = " ".join(str(text).split())
                if not text or float(score) < 0.45:
                    continue
                xs, ys = [p[0] for p in poly], [p[1] for p in poly]
                box = [max(0,int(min(xs)+x0)), max(0,int(min(ys)+y0)),
                       min(width,int(max(xs)+x0)), min(height,int(max(ys)+y0))]
                candidates = []
                for t in tracks:
                    if t["text"] != text or frame_no-t["samples"][-1][0] > max(step*5, round(fps*2)):
                        continue
                    candidates.append((_iou(t["samples"][-1][1], box), t["id"], t))
                overlap, key, track = max(candidates, default=(0,None,None))
                if track is None or overlap < 0.12 or track["text"] != text:
                    key = len(tracks)
                    track = {"id":key,"text":text,"samples":[]}
                    tracks.append(track)
                track["samples"].append([frame_no, box])
                track["box"] = box
                now[key] = track
            last = now
        frame_no += step
    cap.release()
    tracks = [t for t in tracks if len(t["samples"]) >= 2 or (t["samples"] and duration <= 5)]
    if not tracks:
        raise RuntimeError("在选定字幕区域没有识别到可跟踪文字；请调整字幕区域或识别采样间隔")
    for track in tracks:
        track["translation"] = translate(track["text"], target_language)
    Path(str(output)+".tracks.json").write_text(json.dumps(tracks,ensure_ascii=False,indent=2),encoding="utf-8")

    tmp = output.with_name(output.stem+"-video-only.mp4")
    cap = cv2.VideoCapture(str(source))
    writer = cv2.VideoWriter(str(tmp),cv2.VideoWriter_fourcc(*"mp4v"),fps,(width,height))
    if not writer.isOpened():
        cap.release()
        raise RuntimeError("无法初始化字幕合成器，请检查视频编码组件和输出目录权限")
    font_path = Path(font_file)
    font = ImageFont.truetype(str(font_path),max(18,int(height*0.027))) if font_path.is_file() else ImageFont.load_default()
    final_frame=int(duration*fps)
    for fi in range(final_frame):
        ok, frame=cap.read()
        if not ok: break
        canvas=Image.fromarray(cv2.cvtColor(frame,cv2.COLOR_BGR2RGB)); draw=ImageDraw.Draw(canvas)
        for track in tracks:
            samples=track["samples"]
            before=max((row for row in samples if row[0]<=fi),key=lambda row:row[0],default=samples[0])
            after=min((row for row in samples if row[0]>=fi),key=lambda row:row[0],default=samples[-1])
            if min(abs(before[0]-fi),abs(after[0]-fi))>max(step*5,round(fps*2)): continue
            if after[0] == before[0]: box=before[1]
            else:
                ratio=(fi-before[0])/(after[0]-before[0])
                box=[round(a+(b-a)*ratio) for a,b in zip(before[1],after[1])]
            x1,y1,x2,y2=box
            pad=max(3,int((y2-y1)*0.13)); xa,ya=max(0,x1-pad),max(0,y1-pad); xb,yb=min(width,x2+pad),min(height,y2+pad)
            crop=frame[ya:yb,xa:xb]
            if crop.size:
                k=max(3,int(blur)//2*2+1); frame[ya:yb,xa:xb]=cv2.GaussianBlur(crop,(k,k),0)
            canvas=Image.fromarray(cv2.cvtColor(frame,cv2.COLOR_BGR2RGB)); draw=ImageDraw.Draw(canvas)
            text=track["translation"]
            tx=max(0,xa); ty=max(0,ya)
            draw.text((tx,ty),text,font=font,fill="white",stroke_width=max(1,int(height*0.0015)),stroke_fill="black")
        writer.write(cv2.cvtColor(np.asarray(canvas),cv2.COLOR_RGB2BGR))
    cap.release(); writer.release()
    output.parent.mkdir(parents=True,exist_ok=True)
    args=[ffmpeg,"-y","-i",str(tmp),"-i",str(source),"-map","0:v:0","-map","1:a?","-c:v","libx264","-preset","veryfast","-crf","22","-c:a","aac","-t",str(duration),"-movflags","+faststart",str(output)]
    subprocess.run(args,check=True,capture_output=True)
    tmp.unlink(missing_ok=True)
    return output
