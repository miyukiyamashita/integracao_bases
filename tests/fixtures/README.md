# Fixtures sintéticas

`autoria_v2_name_contract.json` preserva o contrato de exemplos do experimento V2, atualmente suspenso. Executar seus testes não retoma o experimento em bancos.

Os quatro CSVs de `pos_integracao/` foram criados manualmente para testar referências e preservação de pares em um clone sem dados privados. Títulos, nomes e IDs são sintéticos; `0000000000000000` é um placeholder Lattes propositalmente inválido. Essas fixtures não representam resultados científicos nem foram extraídas dos experimentos locais.

Os testes adicionais sobre os 23.220 pares dependem do recorte local em `resultados/` e são ignorados explicitamente quando esses arquivos não estão presentes. Não copie dados reais para esta pasta para fazê-los passar.
