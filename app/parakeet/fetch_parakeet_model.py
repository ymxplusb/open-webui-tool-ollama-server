"""fetch the Parakeet TDT 0.6B v3 ONNX export at a pinned revision (fp32 files only)."""
from huggingface_hub import snapshot_download

REPO = 'istupakov/parakeet-tdt-0.6b-v3-onnx'
REV = '8f23f0c03c8761650bdb5b40aaf3e40d2c15f1ce'
FILES = ['config.json', 'vocab.txt', 'nemo128.onnx', 'encoder-model.onnx', 'encoder-model.onnx.data',
         'decoder_joint-model.onnx']
print('model at', snapshot_download(REPO, revision=REV, local_dir='/opt/parakeet/model', allow_patterns=FILES))
