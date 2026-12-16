"""兼容现有微信文档入口。"""
from .deepseek_documents import DeepSeekDocuments as WeChatDocuments

__all__ = ['WeChatDocuments']
