"""Private JSON-lines worker, launched only by the local Studio inference adapter."""
import base64
import contextlib
from io import BytesIO
import json
import math
import os
from pathlib import Path
import sys
import time

models={}
DINO='facebook/dinov3-vitl16-pretrain-lvd1689m'
SIG='google/siglip2-so400m-patch14-384'
REVS={DINO:'ea8dc2863c51be0a264bab82070e3e8836b02d51',SIG:'e8e487298228002f3d8a82e0cd5c8ea9c567f57f'}


def snapshot(name):
    base=Path(os.environ.get('STUDIO_MODEL_CACHE',os.environ.get('HF_HOME',Path.home()/'.cache/huggingface')))
    for root in (base,base/'hub'):
        path=root/('models--'+name.replace('/','--'))/'snapshots'/REVS[name]
        if (path/'config.json').is_file(): return path
    raise ValueError('Pinned model snapshot is unavailable: '+name)


def get_model(name,gpu):
    if name in models: return models[name]
    if name=='buffalo_l':
        from insightface.app import FaceAnalysis
        from pathlib import Path
        from onnxruntime import get_available_providers
        if not all((Path.home()/'.insightface/models/buffalo_l'/n).is_file() for n in ('det_10g.onnx','w600k_r50.onnx')):
            raise ValueError('Local Buffalo-L detection and recognition weights are required.')
        providers=['CUDAExecutionProvider','CPUExecutionProvider'] if gpu else ['CPUExecutionProvider']
        if providers[0] not in get_available_providers(): raise ValueError('Requested device provider unavailable.')
        app=FaceAnalysis(name=name,allowed_modules=['detection','recognition'],providers=providers)
        app.prepare(ctx_id=0 if gpu else -1,det_size=(640,640))
        if any(m.session.get_providers()[0]!=providers[0] for m in app.models.values()):
            raise ValueError('Requested device provider unavailable.')
        models[name]=app
    else:
        import torch
        from transformers import AutoImageProcessor, AutoModel
        device='cuda:0' if gpu else 'cpu'
        if gpu and not torch.cuda.is_available(): raise ValueError('Requested CUDA device unavailable.')
        dtype=torch.bfloat16 if name==DINO else torch.float32
        path=snapshot(name)
        processor=AutoImageProcessor.from_pretrained(path,local_files_only=True)
        model=AutoModel.from_pretrained(path,local_files_only=True,dtype=dtype).to(device).eval()
        models[name]=(processor,model,device,dtype)
    return models[name]


def run(req):
    import numpy as np
    from PIL import Image,ImageOps
    mode=req['mode'];gpu=req['gpu']
    image=None
    if req.get('image'):
        with Image.open(BytesIO(base64.b64decode(req['image'],validate=True))) as src:
            if src.width*src.height>40_000_000: raise ValueError('Reference exceeds 40 megapixels.')
            image=ImageOps.exif_transpose(src).convert('RGB')
    start=time.perf_counter();load_ms=0
    def load(name):
        nonlocal load_ms
        print(json.dumps({'stage':'Loading model'}),file=sys.__stdout__,flush=True)
        t=time.perf_counter(); obj=get_model(name,gpu);load_ms+=(time.perf_counter()-t)*1000
        print(json.dumps({'stage':'Analyzing reference'}),file=sys.__stdout__,flush=True)
        return obj
    faces=[]
    vec=None
    if mode in ('face','crop'):
        if image is None: raise ValueError('Select a reference photo.')
        app=load('buffalo_l')
        bgr=np.asarray(image)[:,:,::-1].copy()
        boxes,points=app.det_model.detect(bgr,max_num=0)
        faces=[list(map(float,box[:4])) for box in boxes]
        if len(faces)>100: raise ValueError('Too many detected faces for interactive review.')
        pick=req.get('face_index')
        if faces and (len(faces)==1 or pick is not None):
            pick=0 if pick is None else pick
            if not 0<=pick<len(faces): raise ValueError('Select one of the detected faces.')
            if mode=='face':
                from insightface.app.common import Face
                obj=Face(bbox=boxes[pick,:4],kps=points[pick],det_score=boxes[pick,4])
                app.models['recognition'].get(bgr,obj);vec=obj.normed_embedding
            else:
                x1,y1,x2,y2=faces[pick]
                side=1.5*max(x2-x1,y2-y1)
                def interval(a,b,extent):
                    size=min(side,extent);lo=max(0,min(extent-size,(a+b-size)/2))
                    return math.floor(lo),math.ceil(lo+size)
                left,right=interval(x1,x2,image.width);top,bottom=interval(y1,y2,image.height)
                image=image.crop((left,top,right,bottom))
        else:
            return dict(status='choose face' if faces else 'no face detected',faces=faces,width=image.width,height=image.height,load_ms=round(load_ms),
                        embedding_ms=round((time.perf_counter()-start)*1000-load_ms))
    if mode!='face':
        import torch
        name=SIG if mode=='siglip' else DINO
        processor,model,device,dtype=load(name)
        with torch.inference_mode():
            if req.get('text'):
                from transformers import AutoTokenizer
                if 'tokenizer' not in models:
                    models['tokenizer']=AutoTokenizer.from_pretrained(snapshot(SIG),local_files_only=True)
                tokens=models['tokenizer']([req['text']],padding='max_length',truncation=True,max_length=64,return_tensors='pt').to(device)
                out=model.get_text_features(**tokens)
            else:
                inputs=processor(images=image,return_tensors='pt').to(device)
                if name==DINO:
                    out=model(pixel_values=inputs['pixel_values'].to(dtype)).pooler_output
                else: out=model.get_image_features(**inputs)
            if not isinstance(out,torch.Tensor): out=out.pooler_output
            vec=out.float().cpu().numpy().reshape(-1)
    if not np.isfinite(vec).all() or not np.linalg.norm(vec): raise ValueError('Invalid inference vector.')
    return dict(status='ready',vector=vec.tolist(),faces=faces,load_ms=round(load_ms),
                embedding_ms=round((time.perf_counter()-start)*1000-load_ms))


if __name__=='__main__':
    for line in sys.stdin:
        try:
            with contextlib.redirect_stdout(sys.stderr): response=run(json.loads(line))
        except Exception as exc:
            message=str(exc)[:420]
            response={'error':message,'device_error':any(x in message.lower() for x in ('out of memory','device unavailable','provider unavailable','cuda failure'))}
        print(json.dumps(response,allow_nan=False),flush=True)
        del line,response
