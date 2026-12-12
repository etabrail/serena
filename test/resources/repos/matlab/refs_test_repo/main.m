%% Section 1: Basic Calculator Operations
calc = Calculator();
sum_result = calc.add(10, 5);
disp(sum_result);

%% Section 2: Static Method Usage
power_result = Calculator.power(2, 10);
power_handle = @Calculator.power;
sectionArr = [power_result + power_handle(2, 3)];
disp(sectionArr);
