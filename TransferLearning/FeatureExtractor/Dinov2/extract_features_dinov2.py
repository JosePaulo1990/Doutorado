# -*- coding: utf-8 -*-
"""
Extração de características usando DINOv2 (PyTorch) para classificação de malware.
Versão adaptada do extract_features_corrigido.py (TensorFlow) para manter 
compatibilidade de saída (CSV/LIBSVM).

DINOv2: https://github.com/facebookresearch/dinov2
"""

import argparse
import csv
import os
import numpy as np
import torch
import torchvision.transforms as T
from PIL import Image


# =============================================================================
# Conversor de Arquivo para Imagem (adaptado para tamanhos maiores)
# =============================================================================
class FileToImageConverter:
    """
    Converte o conteúdo completo de um arquivo em uma representação 
    determinística RGB. Nenhuma informação aleatória é introduzida.
    
    Para DINOv2, o tamanho ideal é 518x518 (múltiplo de 14, patch size do ViT).
    Arquivos maiores são redimensionados por interpolação linear.
    Arquivos menores recebem padding com zero.
    """
    
    def __init__(self, target_size=(518, 518)):
        self.target_size = target_size
        self.target_bytes = target_size[0] * target_size[1] * 3
    
    def _process_file(self, file_path):
        """Lê o conteúdo completo do arquivo como sequência de bytes."""
        with open(file_path, "rb") as f:
            byte_content = f.read()
        if len(byte_content) == 0:
            raise ValueError(f"Arquivo vazio: {file_path}")
        return np.frombuffer(byte_content, dtype=np.uint8)
    
    def _resize_bytes(self, byte_array):
        """Redimensiona deterministicamente a sequência completa de bytes."""
        if len(byte_array) == self.target_bytes:
            return byte_array.copy()
        if len(byte_array) < self.target_bytes:
            resized = np.zeros(self.target_bytes, dtype=np.uint8)
            resized[:len(byte_array)] = byte_array
            return resized
        # Interpolação linear para arquivos maiores
        x_original = np.linspace(0.0, 1.0, num=len(byte_array), endpoint=True)
        x_target = np.linspace(0.0, 1.0, num=self.target_bytes, endpoint=True)
        resized = np.interp(x_target, x_original, byte_array.astype(np.float32))
        return np.clip(resized, 0, 255).astype(np.uint8)
    
    def convert_to_image(self, file_path):
        """Converte arquivo em imagem RGB (H, W, 3) em uint8 [0, 255]."""
        byte_array = self._process_file(file_path)
        resized_bytes = self._resize_bytes(byte_array)
        image = resized_bytes.reshape(self.target_size[0], self.target_size[1], 3)
        if image.shape != (self.target_size[0], self.target_size[1], 3):
            raise ValueError(f"Dimensão inesperada para {file_path}: {image.shape}")
        return image


# =============================================================================
# Extrator de Características DINOv2
# =============================================================================
class DINOv2Extractor:
    """
    Wrapper para o DINOv2 que extrai características da camada CLS token.
    
    Variantes disponíveis:
    - dinov2_vits14     (ViT-Small,  22M params,  384 features)
    - dinov2_vits14_reg (ViT-Small + registers,  384 features) - RECOMENDADO
    - dinov2_vitb14     (ViT-Base,   86M params,  768 features)
    - dinov2_vitb14_reg (ViT-Base + registers,   768 features)
    - dinov2_vitl14     (ViT-Large, 304M params, 1024 features)
    - dinov2_vitg14     (ViT-Giant,  1.1B params, 1536 features)
    """
    
    def __init__(self, variant="dinov2_vits14_reg", device=None, image_size=518):
        self.variant = variant
        self.image_size = image_size
        self.name = f"dinov2_{variant}"
        
        # Seleciona dispositivo automaticamente
        if device is None:
            self.device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
        else:
            self.device = torch.device(device)
        
        print(f"🦖 Carregando {self.variant} em {self.device}...")
        
        # Carrega o modelo via torch.hub (baixa pesos automaticamente)
        self.model = torch.hub.load('facebookresearch/dinov2', self.variant)
        self.model.eval()
        self.model.to(self.device)
        
        # Descobre a dimensão das features (embed_dim)
        self.embed_dim = self.model.embed_dim
        print(f"✅ DINOv2 carregado. Dimensão do vetor de features: {self.embed_dim}")
        
        # Transform de pré-processamento do DINOv2
        # Usa mean/std do ImageNet (padrão do DINOv2)
        self.transform = T.Compose([
            T.ToPILImage(),
            T.Resize(self.image_size, interpolation=T.InterpolationMode.BICUBIC),
            T.CenterCrop(self.image_size),
            T.ToTensor(),
            T.Normalize(mean=[0.485, 0.456, 0.406], 
                        std=[0.229, 0.224, 0.229]),
        ])
    
    def extract_features(self, image_np):
        """
        Extrai o vetor de características (CLS token) de uma imagem.
        
        Args:
            image_np: numpy array (H, W, 3) em uint8 [0, 255]
        
        Returns:
            numpy array de shape (1, embed_dim) com as features
        """
        # Aplica o transform (converte para PIL, redimensiona, normaliza)
        tensor = self.transform(image_np).unsqueeze(0).to(self.device)
        
        # Extrai features (sem gradiente)
        with torch.no_grad():
            # forward_features retorna um dict com 'x_norm_clstoken' (CLS normalizado)
            features_dict = self.model.forward_features(tensor)
            cls_token = features_dict['x_norm_clstoken']  # shape: (1, embed_dim)
        
        return cls_token.cpu().numpy()
    
    def count_params(self):
        return sum(p.numel() for p in self.model.parameters())


# =============================================================================
# Loader do Dataset (streaming)
# =============================================================================
class CustomDatasetLoader:
    """Processa arquivos benignos e malware em streaming."""
    
    def __init__(self, benign_dir, malware_dir, image_size=(518, 518)):
        self.converter = FileToImageConverter(target_size=image_size)
        self.benign_dir = benign_dir
        self.malware_dir = malware_dir
        self.class_names = ["benign", "malware"]
    
    def _iter_files(self):
        """Percorre os arquivos em ordem determinística."""
        for class_name, data_dir in [("benign", self.benign_dir), 
                                      ("malware", self.malware_dir)]:
            if not os.path.isdir(data_dir):
                print(f"Warning: Directory '{data_dir}' does not exist. Skipping {class_name}.")
                continue
            filenames = sorted(
                f for f in os.listdir(data_dir) 
                if os.path.isfile(os.path.join(data_dir, f))
            )
            print(f"Found {len(filenames)} files in {class_name} directory.")
            for filename in filenames:
                yield (class_name, os.path.join(data_dir, filename), filename)
    
    def save_as_libsvm_streaming(self, output_file, extractor):
        """Extrai características e salva em LIBSVM, processando uma amostra por vez."""
        out_dir = os.path.dirname(output_file)
        if out_dir:
            os.makedirs(out_dir, exist_ok=True)
        
        expected_num_features = None
        processed = 0
        errors = 0
        
        with open(output_file, "w", encoding="utf-8") as f:
            for class_name, file_path, filename in self._iter_files():
                label = 0 if class_name == "benign" else 1
                try:
                    image = self.converter.convert_to_image(file_path)
                    features = extractor.extract_features(image)[0]
                    features = np.asarray(features).reshape(-1)
                    
                    if expected_num_features is None:
                        expected_num_features = len(features)
                    elif len(features) != expected_num_features:
                        raise ValueError(
                            f"Número de características inconsistente: "
                            f"esperado {expected_num_features}, obtido {len(features)}."
                        )
                    
                    line = str(label)
                    for j, value in enumerate(features):
                        value = float(value)
                        if value != 0.0:
                            line += f" {j + 1}:{value:.6f}"
                    f.write(line + "\n")
                    processed += 1
                    
                except Exception as e:
                    errors += 1
                    print(f"Erro ao processar {file_path}: {e}")
        
        print(f"LIBSVM salvo em: {output_file}")
        print(f"Amostras processadas: {processed} | Erros: {errors} | "
              f"Características por amostra: {expected_num_features}")
    
    def save_as_csv_streaming(self, output_file, extractor, delimiter=";"):
        """Extrai características e salva em CSV, processando uma amostra por vez."""
        out_dir = os.path.dirname(output_file)
        if out_dir:
            os.makedirs(out_dir, exist_ok=True)
        
        num_features = None
        processed = 0
        errors = 0
        
        with open(output_file, "w", newline="", encoding="utf-8") as f:
            writer = csv.writer(f, delimiter=delimiter)
            for class_name, file_path, filename in self._iter_files():
                label = 0 if class_name == "benign" else 1
                try:
                    image = self.converter.convert_to_image(file_path)
                    features = extractor.extract_features(image)[0]
                    features = np.asarray(features).reshape(-1)
                    
                    if num_features is None:
                        num_features = len(features)
                        header = ["app", "output"] + [f"feature_{i + 1}" 
                                                       for i in range(num_features)]
                        writer.writerow(header)
                    elif len(features) != num_features:
                        raise ValueError(
                            f"Número de características inconsistente: "
                            f"esperado {num_features}, obtido {len(features)}."
                        )
                    
                    row = [filename, label] + [f"{float(v):.6f}" for v in features]
                    writer.writerow(row)
                    processed += 1
                    
                except Exception as e:
                    errors += 1
                    print(f"Erro ao processar {file_path}: {e}")
        
        print(f"CSV salvo em: {output_file}")
        print(f"Amostras processadas: {processed} | Erros: {errors} | "
              f"Características por amostra: {num_features}")


# =============================================================================
# Função Principal
# =============================================================================
def main():
    parser = argparse.ArgumentParser(
        description="Extração de características usando DINOv2 (PyTorch) "
                    "para classificação de malware."
    )
    parser.add_argument(
        "-variant", 
        default="dinov2_vits14_reg",
        choices=[
            "dinov2_vits14", "dinov2_vits14_reg",
            "dinov2_vitb14", "dinov2_vitb14_reg",
            "dinov2_vitl14", "dinov2_vitg14"
        ],
        help="Variante do DINOv2 a ser utilizada."
    )
    parser.add_argument(
        "-data_benign", required=True, type=str,
        help="Diretório contendo arquivos benignos."
    )
    parser.add_argument(
        "-data_malware", required=True, type=str,
        help="Diretório contendo arquivos de malware."
    )
    parser.add_argument(
        "-image_size", type=int, default=518,
        help="Tamanho da imagem de entrada (deve ser múltiplo de 14). Padrão: 518."
    )
    parser.add_argument(
        "-libsvm_file", 
        default="FeatureExtractor/TransferLearningAntivirus_dinov2.libsvm",
        help="Arquivo de saída no formato LIBSVM."
    )
    parser.add_argument(
        "-csv_file", 
        default="FeatureExtractor/TransferLearningAntivirus_dinov2.csv",
        help="Arquivo de saída no formato CSV."
    )
    parser.add_argument(
        "-device", default=None, type=str,
        help="Dispositivo: 'cpu', 'cuda', 'cuda:0', etc. Padrão: auto."
    )
    args = parser.parse_args()
    
    # Validações
    if not os.path.isdir(args.data_benign):
        raise SystemExit(f"Error: Benign directory '{args.data_benign}' does not exist.")
    if not os.path.isdir(args.data_malware):
        raise SystemExit(f"Error: Malware directory '{args.data_malware}' does not exist.")
    if args.image_size % 14 != 0:
        raise SystemExit(
            f"Error: image_size deve ser múltiplo de 14 (patch size do ViT). "
            f"Recebido: {args.image_size}"
        )
    
    os.makedirs("FeatureExtractor/networks/results", exist_ok=True)
    
    print(f"\n{'='*70}")
    print(f"🦖 DINOv2 Feature Extractor para Malware Classification")
    print(f"{'='*70}")
    print(f"Variante: {args.variant}")
    print(f"Tamanho da imagem: {args.image_size}x{args.image_size}")
    print(f"Dispositivo: {args.device or 'auto'}")
    print(f"{'='*70}\n")
    
    # Inicializa o extrator
    extractor = DINOv2Extractor(
        variant=args.variant,
        device=args.device,
        image_size=args.image_size
    )
    
    # Inicializa o loader
    loader = CustomDatasetLoader(
        args.data_benign, 
        args.data_malware,
        image_size=(args.image_size, args.image_size)
    )
    
    print("\n📂 Processamento em streaming: um arquivo por vez.")
    
    # Salva em LIBSVM (descomente se quiser)
    # print(f"\n💾 Salvando características em LIBSVM: {args.libsvm_file}")
    # loader.save_as_libsvm_streaming(args.libsvm_file, extractor)
    
    # Salva em CSV
    print(f"\n💾 Salvando características em CSV: {args.csv_file}")
    loader.save_as_csv_streaming(args.csv_file, extractor, delimiter=";")
    
    print(f"\n✅ Processo concluído. Features extraídas do CLS token do DINOv2.")
    print(f"   Dimensão do vetor: {extractor.embed_dim}")


if __name__ == "__main__":
    main()
