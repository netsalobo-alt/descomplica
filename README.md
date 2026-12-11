<p align="center"><img src="app/static/logo-padrao.png" alt="Norte Telecom" width="200"></p>

# Descomplica

Aplicação web da **Norte Telecom** para baixar os XMLs das notas fiscais de serviço (NFS-e, modelo 13) sem complicação: a pessoa entra com usuário e senha, escolhe a empresa e o mês, e recebe um `.zip` com todos os XMLs e uma planilha de resumo.

Funciona para **Belém, Ananindeua e Parauapebas** (e qualquer município no padrão nacional), porque as notas desses municípios são compartilhadas com o **Ambiente de Dados Nacional (ADN)** da NFS-e. O Descomplica consulta o ADN com o certificado digital A1 da empresa.

## O que tem

- Login com usuário e senha; perfis **Administrador** e **Operador**; troca de senha obrigatória no primeiro acesso; bloqueio após 5 tentativas erradas.
- **Certificados A1** guardados criptografados no servidor (a chave é a `SECRET_KEY`).
- **Empresas e filiais**: cada CNPJ ligado a um certificado.
- **Baixar notas**: por mês ou período, autorizadas e/ou canceladas, pela data de emissão ou competência. O download roda em segundo plano e fica no histórico.
- O `.zip` sai organizado em `CNPJ/AAAA-MM/autorizadas` e `canceladas` (com o XML do evento de cancelamento) e traz `resumo.csv` (abre no Excel).
- Cache local: depois da primeira busca, só o que é novo é baixado do governo.
- **Relatório em PDF** de cada pedido (lista das notas, totais por mês e por empresa), dentro do .zip e com botão na tela.
- **NF-e recebidas (modelo 55)**: as notas de compra em que a empresa é destinatária, pelo serviço de Distribuição de DF-e do Ambiente Nacional (mesmo certificado A1). Notas que vêm só como resumo recebem a *Ciência da Operação* (evento 210210, opcional no pedido) e o XML completo chega numa busca seguinte. A SEFAZ só deixa buscar novidades de novo 1 hora depois de não haver mais documentos e só guarda os últimos 90 dias: peça com frequência. As NF-e e NFCom **emitidas** pela própria empresa não vêm por esse serviço.
- **NF-e (55) e NFCom (62) emitidas**: vêm do IXC Provedor (o sistema emissor guarda os XMLs autorizados), pelo botão de Relatórios fiscais > Baixar|Imprimir NF. Esse botão não existe na API do IXC: o Descomplica entra no painel com um usuário próprio (`IXC_USUARIO`, `IXC_SENHA` e, se houver 2FA, `IXC_2FA_SEGREDO`) e usa o token da API (`IXC_TOKEN`) só para achar as filiais; cada empresa do Descomplica é casada com a filial do IXC pelo CNPJ.

## Instalar no Portainer

### 1. Gere uma chave secreta

Em qualquer terminal: `openssl rand -hex 32`. Guarde esse valor em lugar seguro: **se ele mudar, os certificados cadastrados precisam ser enviados de novo.**

### 2. Crie a stack

Antes, aponte o DNS do domínio escolhido (ex.: `descomplica.nortetelecom.net.br`) para o servidor.

Portainer → **Stacks → Add stack** → nome `descomplica` → **Repository**:

- Repository URL: `https://github.com/netsalobo-alt/descomplica`
- Reference: `refs/heads/main`
- Compose path:
  - `docker-compose.yml` → **Swarm + Traefik** (padrão do servidor: rede `Mosqueironet`, HTTPS Let's Encrypt, sem porta publicada)
  - `docker-compose.standalone.yml` → Docker sem Swarm, publica a porta `8080` (rede interna)
  - `docker-compose.build.yml` → Docker sem Swarm, o Portainer constrói a imagem a partir do código

Em **Environment variables**, adicione:

| Variável | Obrigatória | Exemplo / padrão |
| --- | --- | --- |
| `DOMINIO` | não (Swarm) | padrão `descomplica.nortetelecom.net.br` |
| `SECRET_KEY` | sim | o valor gerado no passo 1 |
| `ADMIN_SENHA` | recomendado | senha inicial do admin (troca no 1º acesso). Se vazio, uma senha é gerada e aparece no log do container |
| `ADMIN_USUARIO` | não | `admin` |
| `PORTA` | não (standalone) | `8080` |
| `COOKIE_SEGURO` | não (standalone) | `1` quando estiver atrás de HTTPS. Na stack Swarm já vem `1` |
| `NFSE_AMBIENTE` | não | `producao` (ou `homologacao` para testes) |
| `DIAS_GUARDAR_ARQUIVOS` | não | `30` (zips mais antigos são apagados) |
| `IXC_URL` | não | endereço do IXC Provedor, ex. `https://ixc.suaempresa.com.br` |
| `IXC_TOKEN` | não | token de um usuário da API do IXC, no formato `id:token` (só leitura) |
| `IXC_USUARIO` | não | e-mail de um usuário do painel do IXC só para o Descomplica (permissão em Relatórios fiscais > Baixar\|Imprimir NF) |
| `IXC_SENHA` | não | senha desse usuário |
| `IXC_2FA_SEGREDO` | não | chave secreta do 2FA desse usuário (o texto do QR code do autenticador); o Descomplica gera o código de 6 dígitos |
| `IXC_FILIAIS` | não | `cnpj=id_filial,...` se o usuário da API não puder listar as filiais |

Clique em **Deploy the stack**. O app abre em `https://DOMINIO` (Swarm) ou `http://SEU-SERVIDOR:8080` (standalone).

> Se o pacote do GHCR estiver privado, o deploy falha com `unauthorized`: deixe o pacote público em GitHub → Packages → descomplica → Package settings, ou cadastre o registry `ghcr.io` no Portainer com um token `read:packages`.

### 3. Primeiro acesso

1. Entre com `admin` e a `ADMIN_SENHA`; crie sua senha.
2. **Certificados** → envie o `.pfx` da Norte Telecom e a senha dele. A empresa do CNPJ do certificado é criada sozinha.
3. **Empresas** → adicione as filiais (CNPJs de Belém, Ananindeua, Parauapebas...) apontando para o certificado.
4. **Usuários** → crie o acesso de quem vai usar. A senha temporária aparece na tela uma vez.

### HTTPS

Coloque o Descomplica atrás do seu proxy (Nginx Proxy Manager, Traefik, Caddy) com HTTPS e defina `COOKIE_SEGURO=1`. O certificado digital trafega no envio pelo navegador, então **não use sem HTTPS fora da rede interna**.

### Atualizar

A cada push na `main`, o GitHub Actions publica `ghcr.io/netsalobo-alt/descomplica:latest`. No Portainer: abra a stack → **Update the stack** com **Re-pull image and redeploy** marcado. Os dados ficam no volume `descomplica_dados`.

### Backup

Tudo fica no volume `descomplica_dados` (`/data`): banco SQLite (`descomplica.db`), cache dos XMLs e zips. Faça backup desse volume e guarde a `SECRET_KEY` junto.

## Observações

- **Belém antes de 2026:** o compartilhamento com o ambiente nacional começou em 01/01/2026. Notas mais antigas de Belém podem não estar no ADN e devem ser baixadas no portal da SEFIN.
- Na primeira utilização, compare a quantidade de notas de um mês com o portal de cada prefeitura.
- Filial que der erro de permissão pode precisar do próprio certificado ou de procuração no portal nacional.
- O certificado nunca é exposto: fica cifrado no banco e só é aberto em memória durante a consulta.

## Desenvolvimento

```bash
pip install -r requirements.txt
SECRET_KEY=$(openssl rand -hex 32) DATA_DIR=./data ADMIN_SENHA=admin12345 uvicorn app.main:app --reload
# ou, com o ADN simulado (120 notas de teste):
pip install uvicorn && python tests/servidor_simulado.py   # http://127.0.0.1:8765  admin / admin12345
```

Em `ferramentas/baixar_nfse.py` está a versão de linha de comando (mesma lógica, sem interface).

---
Norte Telecom · Parauapebas, Curionópolis e Ananindeua (PA)
