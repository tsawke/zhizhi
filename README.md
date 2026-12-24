# 致知计划积分平台

[English](README.en.md) | [使用教程](致知计划积分平台使用教程.md)

平台使用 Django 管理学习小组、活动记录和学期积分。参与者可以提交材料、核对积分和申请复核，管理员可以审核记录并导出账单。

## 本地试用

在空白测试目录中启动，使用虚构数据体验注册和积分流程。

```sh
python -m pip install -r requirements.txt
python manage.py migrate
python manage.py setup_zhizhi --demo --invite student
python manage.py runserver 127.0.0.1:8000
```

本地数据默认写入 `work/data`。使用 `python manage.py test` 运行测试。独立部署时请设置 `DJANGO_SECRET_KEY` 和 `DJANGO_HOSTS`。`ZHIZHI_PUBLIC_HOST` 指定邀请链接的主机名，需包含在允许访问的主机列表中。接入外部身份系统时，配置 `ZHIZHI_OWNER_USERNAME`、`ZHIZHI_IDENTITY_SOCKET` 和 `ZHIZHI_OWNER_PASSWORD_URL`。服务配置和运行数据保存在版本库之外。
