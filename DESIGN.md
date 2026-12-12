# Design Doc

## 1. User story

Insider Detective is a tool that is designed to make investigate related party transactions much easier.These information are crucial for investigatin corporate governance, whether for shareholders or governance analysts. They can use this website as an assistant when investigating company's material transactions.

User story: As a shareholders/governance analysts, I want to easily investigate material transactions and trace transactions between different company's CEO/boards, so that I can make inform decision when making investment regarding to corporate governence and leader ethics.

## 2. Design

Related party/person transactions information usually resides on public report such as 10-K or Proxy Statement, which can be access using free API through SEC EDGAR (proxy filings).

Agents work together to sweep information from these filings. There are three main parts to pull data from filing into our database

1. Sweeper. This task is started and finished once in background, it pre swept all 150 companies, one by one. It is consisted of

- A lead agent that splits the filings into multiple parts
- Reseachers (3-5 agents) that read each part of the filing and pull out related party transaction, names of related people, and amount of the transaction
- The lead agent will merges results from researchers in the end.

2. Calculator

- This part is responsible for running fixed codebase math rules for testing materiality of the transaction using either NYSE or Nasdaq rules

3. Analyst

- This is a Text2SQL part that is responsible for answering user's question. It does that by using live database and schema to build instruction and queries. It is also responsible for drawing cahrts and linking information back to exact excerpts in the filings.

All agents communicate through data inside the database, once the data has been swept and store in the database, analyst agent only has READ access to the database.

## 3. Evaluation

From the user story, it is important for user to be able to ask questions across companies and trust the model's output. so there are two parts that need to be evaluated, extraction and analyzing part.

- Extraction is verified against ground truth that was read and prepare by hand from the actual report. The agent performance on the test set was 10/11 pass. The one failed label varied from run to run and was sometimes correct. This shows that the model can still vary across different runs.

- Analyzing is evaluated with 15 prepared questions which get tested three times. The results were as follows:
  - pass@1 = 1
  - pass@2 = 1
  - pass@3 = 1
  - pass^3 = 1

## 4. Token cost

The application uses two Gemini model: Gemini 3.5 Flash and Gemini 3.5 Flash-lite. The former one for Lead and Analyst agents, the latter for Reseachers agent

There are two main token-consuming tasks in this application.

The first one is sweeping task, one company uses about $0.12. Therefore, the full 150 companies sweep uses $18.61 in total

The second task is question answering task, the Analyst agent uses about $0.21 to answer each questions. This is because one question requires about ten model calls, and about 100,000 input tokens.

## 5. Metrics

If I were to scale this up to many users, I would still need to track multiple metrics across the application

- Correctness: the model should still be able to pass^k test on every re-run

- Speed of question answering: the agents should be able to answer to questions in similar time across multiple test data set.

- Reliability: API call and database query errors has to me trace and monitor, as well as memory usage.

## 6. Risks

The part that I was most worry about was extracting data, because related party transaction data lives in 10-K or Proxy Statement, which is always written with complex, long, and vague legal term. The format is also different across companies. However, by having lead agent splitting works to researcher agents, the model performance passed the evaluation at 10/11. This prove that the extracted result is reliable but still have room for improvement in the future.
